---
okf_summary_path: okf/architectures/conversion-import-boundary.md
---

> **OKF summary:** [`okf/architectures/conversion-import-boundary.md`](../../../okf/architectures/conversion-import-boundary.md)
> This legacy document remains the complete reference until migration is verified.

# Canonical Private Apps and Durable Import Reports Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Register a canonical dataset's unknown-but-complete manifest apps as private, dataset-bound records that no shared-catalog reader can reach, bind every member task's app reference to exactly one reviewed *or* private component, and persist one append-only `import_attempts` row for every write-mode terminal report so an operator can read back why an import ended the way it did after the process that ran it is gone.

**Architecture:** Keep merged M2's three phases — read-only `precheck`, receipt-verified `upload`, one lock-reacquiring publication transaction — and widen only what each phase resolves. `_classify_locked` gains one branch: a manifest app whose slug the shared catalog does not own at all is *unknown*, and an unknown app that passes a named completeness gate becomes a `PrivateAppPlan` instead of a `ResolvedComponent`. `upload` stops keying its receipts on resolution and keys them on app identity, so it uploads reviewed and private component trees through the identical path. `_publish_locked` writes the private aggregate — `dataset_private_apps` plus its tool and credential children plus `canonical_dataset_private_components` — beside M2's reviewed `canonical_dataset_components`, and two new deferred triggers prove the two component tables are disjoint per app identity and that every `canonical_dataset_tasks.app_identities` entry resolves across their union. Durability is one row per terminal report: written inside the publication transaction where a publication transaction exists, and in its own short transaction where the refusal happened before one.

**Tech Stack:** Python 3.12, asyncio, Pydantic v2, SQLAlchemy 2 async ORM, PostgreSQL advisory locks and deferred constraint triggers, Alembic, `ObjectStorage` (`LocalFileStorage`/native `GcsStorage`), pytest, argparse CLI.

---

## Scope and non-negotiable constraints

- Base the work on exact clean commit `c437ebc` (`origin/main`, which includes merged M2 at `50a515e`) and migration head `116a1b2c3d4e`. Nothing between `50a515e` and `c437ebc` touches `services/api/migrations/versions/`, so `116a1b2c3d4e` is still the single head this milestone descends from — verify with `git diff --name-only 50a515e c437ebc -- services/api/migrations/versions/` before writing the migration.
- Schema is the principal's **Option B** (M3 ruling 1). Do not add a `dataset_scope_id` column to `catalog_apps` or `registry_components`, do not change ticket 113's global `catalog_apps.slug` uniqueness or `registry_components (org, name, version)` uniqueness, and do not modify M2's `canonical_dataset_components` table or its `validate_canonical_component_binding()` trigger.
- **Private is structural, not a flag.** `dataset_private_apps` has no `review_state`, `visibility`, `published`, `shared`, or `community` column of any kind, and no foreign key into `catalog_apps` or `registry_components`. There is no value a raw INSERT could set to make a private app shared, which is what makes 116-D5 a property of the schema rather than of the code that writes it (CLAUDE.md standing intuition #4 and #5).
- **Credential values have no column.** `dataset_private_app_credentials` carries `env_var`, `description`, `required`, `third_party_api` and nothing else. A test asserts the exact column set so a later `value`/`secret`/`token` column fails the suite rather than shipping.
- Unknown-app registration requires a *complete* proposal. Nothing is synthesized. M1 already refuses an app with no `install_lines`, a missing 40-hex `source_commit`, a stateful app with no dump contract, and duplicate app identities; this milestone adds the residue the publisher can see and M1 cannot.
- An app whose slug the shared catalog already owns is never registered private, in any review state. A catalog-known app follows M2's reviewed path unchanged and reaches exactly M2's outcomes.
- `import_attempts` is write-mode only, append-only, and retention is ticket 110's (M3 ruling 2). `dry_run_valid` never writes a row — M1's dry run composes `RejectingDatasetPublisher` and holds no session, and a durable write there would add the one database call that path exists to prove never happens.
- **One `import_attempts` row per terminal report `publish` returns, and none otherwise.** A propagating storage error, a post-upload database failure, and cancellation return no report and write no row. This is the same fail-closed edge M2 drew between "terminal report" and "exception propagates".
- No new HTTP route. The durable read path is `read_import_attempts` in `harbor_dataset_publish` and one `ge-ingest dataset-attempts` subcommand that calls it (116-E1).
- Keep every M2 invariant: importer-owned snapshot cleanup, duplicate short-circuit before any upload, deterministic lock order, re-attestation under the publication transaction's own locks, receipt verification before any relational write, and `SET CONSTRAINTS ALL IMMEDIATE` inside `_publish_locked`.
- Keep human-authored production additions at or below 2,300 lines; 2,500 is a hard stop (M3 ruling 4). Tests and the generated migration are measured separately.
- Use a unique database name for every implementation/review/acceptance run. Do not run `dropdb`, `DELETE`, `TRUNCATE`, or GCS deletion commands. Content-addressed acceptance objects and acceptance databases remain as immutable evidence.

## Names fixed once, used everywhere

Every task below uses these exact names. Do not rename, abbreviate, or introduce a synonym in a later task.

| kind | name |
|---|---|
| table | `dataset_private_apps`, `dataset_private_app_tools`, `dataset_private_app_credentials`, `canonical_dataset_private_components`, `import_attempts` |
| ORM | `DatasetPrivateApp`, `DatasetPrivateAppTool`, `DatasetPrivateAppCredential`, `CanonicalDatasetPrivateComponent`, `ImportAttempt` |
| SQL function | `validate_canonical_app_binding_exclusive()`, `validate_canonical_task_app_binding()`, `forbid_import_attempt_mutation()` |
| service type | `PrivateAppPlan`, `ImportAttemptRecord` |
| service function | `private_app_completeness_gap`, `_resolve_app_locked`, `_write_private_apps`, `_record_attempt`, `read_import_attempts` |
| publisher method | `PostgresDatasetPublisher._record_terminal` |
| test support | `write_private_app_fixture`, `canonical_private_app_fixture`, `canonical_private_app_import`, `PrivateProjection`, `read_private_projection`, `shared_catalog_row_counts`, `import_attempt_rows` |
| CLI | `ge-ingest dataset-attempts`, `_run_dataset_attempts` |
| migration | revision `116b1c2d3e4f`, down revision `116a1b2c3d4e` |

## File map

### Create

- `services/api/migrations/versions/20260825_0200_116_private_apps_and_import_attempts.py` — migration `116b1c2d3e4f`, descending directly from `116a1b2c3d4e`; creates the five tables, their exact composite constraints, the two deferred binding triggers, and the append-only trigger pair.
- `services/api/src/ge_api/db/tables/dataset_private_apps.py` — ORM mappings for `DatasetPrivateApp`, `DatasetPrivateAppTool`, `DatasetPrivateAppCredential`, and `CanonicalDatasetPrivateComponent`.
- `services/api/tests/test_harbor_dataset_reports.py` — durable-attempt terminal coverage, append-only enforcement, and the C5 restart/readback test.

### Modify

- `services/api/src/ge_api/db/tables/canonical_datasets.py:28-40, append after current line 260` — add the `ImportAttempt` mapping to the canonical-import family it belongs to, and extend the module docstring with the disjoint-binding rule.
- `services/api/src/ge_api/db/tables/__init__.py:14-177` — export the five new mappings.
- `services/api/src/ge_api/services/harbor_dataset_import.py:96-105` — append `private_app_total: int = 0` to `ImportReport`; it is the observable that says how many apps this import registered privately, and the durable row and the CLI both read it. A trailing default keeps every existing positional construction (including `CapturingPublisher`) valid.
- `services/api/src/ge_api/services/harbor_dataset_publish.py:1-65, 110-126, 248-296, 305-324, 375-436, 453-575, 577-648` — add `PrivateAppPlan`, `private_app_completeness_gap`, `_resolve_app_locked`, the private branch inside `_classify_locked`, identity-keyed `UploadedComponent`, `_write_private_apps`, `ImportAttemptRecord`, `_record_attempt`, `read_import_attempts`, and `_record_terminal`; extend the module docstring with the unknown-app branch and the durability rule.
- `services/api/src/ge_api/cli.py:145-263, 773-833, 1641-1660` — add the `dataset-attempts` subparser, `_run_dataset_attempts`, and its dispatch arm; print `private_app_total` in the canonical write summary.
- `services/api/tests/harbor_dataset_test_support.py:151-232, 759-793, 877-1000, append after current line 1290` — add `write_private_app_fixture`, its two fixtures, `PrivateProjection`/`read_private_projection`, `shared_catalog_row_counts`, `import_attempt_rows`, and `seed_private_case`.
- `services/api/tests/test_harbor_dataset_apps.py:58-70, append after current line 150` — drop the `unknown` row from the reviewed refusal matrix (M3 moves that case to the private path) and add the five ticket-named private-app tests.
- `services/api/tests/test_harbor_dataset_constraints.py` — add raw-SQL cases for private identity, disjointness, task-app binding, credential column shape, and `import_attempts` immutability.
- `services/api/tests/test_migrations.py` — assert exact parent/head for `116b1c2d3e4f`, schema parity, and guarded downgrade.
- `services/api/tests/test_harbor_dataset_import.py` — assert `private_app_total` on the M2 reviewed path stays `0` and that failure/cancellation terminals still write no attempt row.
- `services/api/tests/test_harbor_dataset_import_cli.py` — `dataset-attempts` argument parsing, output shape, and exit codes.
- `services/api/tests/test_z_harbor_dataset_concurrency.py` — two datasets registering the same private app slug both publish, on independent connections.

## Outcome vocabulary

M2's table is unchanged except for the two rows marked **new**. Every row that returns an `ImportReport` also writes exactly one `import_attempts` row.

| Condition | `ImportReport.status` | Diagnostic code | durable row |
|---|---|---|---|
| First complete publication | `accepted` | none | in the publication transaction |
| Exact sequential/concurrent replay | `duplicate` | none | own short transaction (precheck) or the publication transaction (final classify) |
| Same canonical identity, different manifest | `refused` | `identity_conflict` | own short transaction |
| Occupied Harbor task identity without the declared digest | `refused` | `task_identity_conflict` | own short transaction |
| Catalog owns the slug but no single active approved reviewed component | `unsupported` | `unsupported_app_definition` | own short transaction |
| Catalog owns the slug, active reviewed component exists, exact digest absent or ambiguous | `refused` | `reviewed_component_conflict` | own short transaction |
| **new** — Catalog does not own the slug, proposal is complete | `accepted` | none | in the publication transaction; app registered private |
| **new** — Catalog does not own the slug, proposal is incomplete | `unsupported` | `unsupported_app_definition` | own short transaction |
| Any manifest/task/component upload receipt differs | `refused` | `publication_conflict` | own short transaction |
| Storage raises before publication | exception propagates after zero relational writes | no terminal report | **none** |
| Post-upload relational statement/commit fails | exception propagates after rollback | no terminal report | **none** |
| Caller cancellation | cancellation propagates | no terminal report | **none** |

## The unknown-app decision, stated once

`_resolve_app_locked` answers one question per manifest app, in this exact order. Every branch is reachable and every branch has a named test.

1. **Is the slug known to the shared catalog at all?** `SELECT 1 FROM catalog_apps WHERE slug = :slug LIMIT 1`, with no version, review-state, or component predicate. This deliberately ignores everything M2's resolution query filters on, because the question here is ownership of a name, not fitness of a row.
2. **Slug is known** → run M2's existing resolution unchanged (slug **and** version **and** component name **and** component version, then approved app, approved `catalog_app` component, not superseded, then exactly one exact digest). Its four outcomes are exactly M2's, so `app_unapproved`, `component_unapproved`, `superseded`, `name_mismatch`, and `version_mismatch` still reach `unsupported_app_definition` and `ambiguous`/`digest_mismatch` still reach `reviewed_component_conflict`. **A catalog-known app is never registered private, in any review state** — otherwise an import could route around a rejected security review by declaring a component the reviewer refused.
3. **Slug is unknown** → run `private_app_completeness_gap`. A non-`None` gap is `unsupported_app_definition` (status `unsupported`, kind `app`), unchanged from M2's code for this status. `None` yields a `PrivateAppPlan`.

`private_app_completeness_gap` is the residue M1 cannot see, and each check cites the field the proof names as absent from the corpus (`116-harbor-dataset-import.md:126-129`):

- `definition.is_stateful and definition.seed_data_digest is None` — M1's model requires the dump contract for a stateful app but not the seed digest, and the corpus has real seed bytes with nothing computing a digest over them.
- `definition.seed_data_digest is not None and seed_data_digest not in declared object digests` — a seed digest the manifest inventory does not carry is a promise the store cannot keep, the same fail-closed rule `_require_declared_objects_present` applies to the publication as a whole.

**An empty `tools` array is complete, and is accepted** (principal ruling, 2026-08-25). Resources-only MCP servers are legitimate, and M3 ruling 3's manual destructive-tool review applies to the tools an app *declares* — an app declaring none has a reviewable surface of zero, not an unreviewable one. V1's closed `AppDefinition` already requires the `tools` key to be present, so "no tools" is a stated fact rather than an omission, and the gate does not test it. Do not add a length check here or a `CHECK (array_length(...))` on `dataset_private_app_tools`.

## Locks: what is added, and what is deliberately not

M2's `_lock_publication_identities` already takes `ge:component:{identity}` for every entry in `validated.components`, and `validated.components` is every manifest app — reviewed and private alike. That lock is retained and now covers private identities too; no new key is introduced.

No per-dataset private-app lock is added, because nothing contends on one. A private app is keyed `(dataset_id, app_identity)` and `dataset_id` is the publication's own primary key, so two concurrent imports can collide on a private app only by colliding on the dataset identity first — which the `ge:dataset:` lock and `identity_conflict` already settle. Two *different* datasets declaring the same private slug are supposed to coexist (the unknown-app contract, `116-harbor-dataset-import.md:748-751`), and Task 8 proves it on independent connections. Adding a lock that only ever succeeds would be scaffolding that reads like protection.

## Constraint identifier length

Postgres truncates identifiers at 63 bytes and M2 already had to shorten four check names for it. `canonical_dataset_private_components` is 36 characters, so its convention-expanded prefix `ck_canonical_dataset_private_components_` is 40 and leaves 23 for the constraint's own name — `digest_check("layer_manifest_digest")` produces `layer_manifest_digest_format` (28) and would be silently truncated into a collision. **Every constraint on that table carries an explicit name of at most 23 characters**, and Task 1 adds a test that asserts no constraint or index created by this migration exceeds 63 bytes.

## Required unique-database preamble

Before the first PostgreSQL-backed pytest command in each fresh task shell, run this exact function and call it with that task number (for example, `p116_use_unique_db 4`). Reuse that database only within the current task; a later task or rerun calls the function again and receives a new name.

```bash
set -o pipefail
p116_use_unique_db() {
  local task_number="$1"
  export P116_TASK_DB="ge_test_p116_m3_t${task_number}_$(date +%Y%m%d%H%M%S)_$$"
  createdb -h localhost -U ge "$P116_TASK_DB"
  export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_TASK_DB"
}
```

Expected: `createdb` exits 0 and `GE_API_TEST_DATABASE_URL` names a database that did not exist before this task. Keep it as evidence; never destructively reset or clean it.

---

### Task 1: Add the private-app aggregate, the durable attempt log, and raw-SQL integrity

**Files:**
- Create: `services/api/src/ge_api/db/tables/dataset_private_apps.py`
- Create: `services/api/migrations/versions/20260825_0200_116_private_apps_and_import_attempts.py`
- Modify: `services/api/src/ge_api/db/tables/canonical_datasets.py`
- Modify: `services/api/src/ge_api/db/tables/__init__.py`
- Modify: `services/api/tests/test_migrations.py`
- Modify: `services/api/tests/test_harbor_dataset_constraints.py`

- [ ] **Step 1: Write the failing ORM and migration-parent tests**

Add to `test_migrations.py`:

```python
def test_private_app_migration_descends_from_the_merged_m2_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_revision("116b1c2d3e4f")

    assert revision is not None
    assert revision.down_revision == "116a1b2c3d4e"
    assert scripts.get_heads() == ["116b1c2d3e4f"]
```

Add to `test_harbor_dataset_constraints.py`:

```python
def test_private_app_models_name_exact_tables() -> None:
    assert DatasetPrivateApp.__tablename__ == "dataset_private_apps"
    assert DatasetPrivateAppTool.__tablename__ == "dataset_private_app_tools"
    assert (
        DatasetPrivateAppCredential.__tablename__ == "dataset_private_app_credentials"
    )
    assert (
        CanonicalDatasetPrivateComponent.__tablename__
        == "canonical_dataset_private_components"
    )
    assert ImportAttempt.__tablename__ == "import_attempts"


def test_private_app_has_no_column_that_could_make_it_shared() -> None:
    """116-D1/D5 as a property of the schema, not of the writer.

    There is no `review_state`, no `visibility`, no `published` flag and no
    foreign key into `catalog_apps` or `registry_components`. A raw INSERT
    that bypasses the service entirely still cannot produce a shared app,
    which is the only version of "private by default" a forgotten flag
    cannot undo.
    """
    columns = {column.name for column in DatasetPrivateApp.__table__.columns}
    forbidden = {
        "review_state",
        "reviewed_by",
        "visibility",
        "published",
        "shared",
        "community",
        "is_public",
        "app_id",
        "component_id",
    }

    assert columns & forbidden == set()
    assert DatasetPrivateApp.__table__.foreign_key_constraints
    assert all(
        constraint.referred_table.name == "canonical_dataset_publications"
        for constraint in DatasetPrivateApp.__table__.foreign_key_constraints
    )


def test_private_credentials_declare_names_and_never_values() -> None:
    """116-D4 as a column set, so a future `value` column fails here."""
    assert {
        column.name for column in DatasetPrivateAppCredential.__table__.columns
    } == {
        "dataset_id",
        "app_identity",
        "env_var",
        "description",
        "required",
        "third_party_api",
    }


def test_migration_identifiers_fit_postgres() -> None:
    """63 bytes, or Postgres truncates two names into one constraint."""
    tables = (
        DatasetPrivateApp.__table__,
        DatasetPrivateAppTool.__table__,
        DatasetPrivateAppCredential.__table__,
        CanonicalDatasetPrivateComponent.__table__,
        ImportAttempt.__table__,
    )
    names = [
        constraint.name
        for table in tables
        for constraint in table.constraints
        if constraint.name is not None
    ] + [index.name for table in tables for index in table.indexes]

    assert names
    assert [name for name in names if len(str(name).encode()) > 63] == []
```

- [ ] **Step 2: Run the tests to verify the causal RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 1
uv run pytest services/api/tests/test_migrations.py::test_private_app_migration_descends_from_the_merged_m2_head services/api/tests/test_harbor_dataset_constraints.py::test_private_app_models_name_exact_tables -q
```

Expected: collection fails because `ge_api.db.tables` does not export `DatasetPrivateApp`. This is causal because the first required M3 type is absent on the merged M2 base; do not proceed unless this exact missing-name failure is observed.

- [ ] **Step 3: Add the ORM mappings**

Create `dataset_private_apps.py` with these complete mappings, then add `ImportAttempt` to `canonical_datasets.py` and export all five from `db/tables/__init__.py`.

```python
from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class DatasetPrivateApp(Base):
    """One unknown-but-complete manifest app, bound to one published dataset.

    Deliberately not a `catalog_apps` row with a scope column. There is no
    field here an import could set to publish this into the shared catalog,
    and no foreign key a catalog reader could join through -- so
    `GET /catalog/apps` and ticket 113's selector cannot see it by
    construction rather than by remembering to filter. Promotion is a
    separate INSERT through the existing security-review path, and it leaves
    this row alone as the historical record of what the import observed.
    """

    __tablename__ = "dataset_private_apps"
    __table_args__ = (
        sa.UniqueConstraint(
            "dataset_id",
            "app_identity",
            "component_digest",
            name="uq_dataset_private_apps_exact",
        ),
        sa.CheckConstraint(
            "transport IN ('stdio','sse','streamable-http')",
            name="transport_closed",
        ),
        sa.CheckConstraint(
            "source_commit ~ '^[0-9a-f]{40}$'", name="source_commit_shape"
        ),
        sa.CheckConstraint(
            "source_repo_url LIKE 'https://%'", name="source_repo_https"
        ),
        sa.CheckConstraint(
            "(transport = 'stdio' AND command IS NOT NULL AND url IS NULL) OR "
            "(transport <> 'stdio' AND command IS NULL AND url IS NOT NULL)",
            name="endpoint_matches_transport",
        ),
        sa.CheckConstraint(
            "NOT is_stateful OR (state_dump_command IS NOT NULL "
            "AND state_dump_path IS NOT NULL AND seed_data_digest IS NOT NULL)",
            name="stateful_contract_complete",
        ),
        sa.CheckConstraint(
            "array_length(install_lines, 1) >= 1", name="install_lines_present"
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest",
            name="component_distinct_digests",
        ),
        sa.CheckConstraint(
            "length(app_identity) > 0 AND length(app_slug) > 0 "
            "AND length(app_version) > 0 AND length(name) > 0 "
            "AND length(license_expression) > 0 AND length(component_path) > 0",
            name="private_app_text_nonempty",
        ),
        digest_check("component_digest"),
        digest_check("layer_manifest_digest"),
        digest_check("seed_data_digest"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    app_slug: Mapped[str] = mapped_column(sa.Text, nullable=False)
    app_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    layer_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text)
    source_repo_url: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_commit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    license_expression: Mapped[str] = mapped_column(sa.Text, nullable=False)
    transport: Mapped[str] = mapped_column(sa.Text, nullable=False)
    command: Mapped[str | None] = mapped_column(sa.Text)
    args: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    url: Mapped[str | None] = mapped_column(sa.Text)
    image_ref: Mapped[str | None] = mapped_column(sa.Text)
    install_lines: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    is_stateful: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    seed_data_digest: Mapped[str | None] = mapped_column(sa.Text)
    state_dump_command: Mapped[str | None] = mapped_column(sa.Text)
    state_dump_path: Mapped[str | None] = mapped_column(sa.Text)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class DatasetPrivateAppTool(Base):
    """The exact tool surface the proposal declared.

    `is_destructive` is imported as declared and never inferred. M3 ruling 3
    keeps the manual destructive-tool review mandatory even while the app is
    private, and this row is what that review points at.
    """

    __tablename__ = "dataset_private_app_tools"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity"),
            ("dataset_private_apps.dataset_id", "dataset_private_apps.app_identity"),
            name="fk_dataset_private_app_tools_owner",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(name) > 0", name="tool_name_nonempty"),
    )

    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    description: Mapped[str | None] = mapped_column(sa.Text)
    is_destructive: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)


class DatasetPrivateAppCredential(Base):
    """A secret the proposal says the app needs. Declared, never stored.

    There is no value column and there will not be one: the closed M1
    `AppCredential` model has no field to carry a value, and this table has
    no column to receive one, so 116-D4 holds at both ends of the seam.
    """

    __tablename__ = "dataset_private_app_credentials"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity"),
            ("dataset_private_apps.dataset_id", "dataset_private_apps.app_identity"),
            name="fk_dataset_private_app_credentials_owner",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("length(env_var) > 0", name="env_var_nonempty"),
    )

    dataset_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    env_var: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    description: Mapped[str | None] = mapped_column(sa.Text)
    required: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    third_party_api: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)


class CanonicalDatasetPrivateComponent(Base):
    """The private half of a publication's component binding.

    Deliberately a separate table from M2's `canonical_dataset_components`
    rather than a nullable column on it: the two carry different foreign
    keys (one into the reviewed registry, one into this dataset's own private
    aggregate) and answer to different lifecycles. A deferred trigger proves
    an app identity appears in exactly one of them per dataset.
    """

    __tablename__ = "canonical_dataset_private_components"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "app_identity", "component_digest"),
            (
                "dataset_private_apps.dataset_id",
                "dataset_private_apps.app_identity",
                "dataset_private_apps.component_digest",
            ),
            name="fk_private_component_exact",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "length(app_slug) > 0 AND length(app_version) > 0",
            name="text_nonempty",
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest", name="distinct_digests"
        ),
        sa.CheckConstraint(
            "component_digest ~ '^sha256:[a-f0-9]{64}$'", name="comp_digest_fmt"
        ),
        sa.CheckConstraint(
            "layer_manifest_digest ~ '^sha256:[a-f0-9]{64}$'", name="layer_digest_fmt"
        ),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    app_slug: Mapped[str] = mapped_column(sa.Text, nullable=False)
    app_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    layer_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
```

`ImportAttempt` goes in `canonical_datasets.py`, beside the publication it records:

```python
class ImportAttempt(Base):
    """One append-only receipt per write-mode terminal import report.

    Written in the publication transaction where there is one, so an accepted
    dataset and the row saying it was accepted commit or roll back together.
    A refusal reached before that transaction gets its own short one, because
    the alternative is a terminal state nobody can read back.

    Append-only in V1 and never rewritten by a replay: an exact replay appends
    a second `duplicate` row rather than updating the first. The log is a
    receipt, not a memoization cache -- the classification is re-derived from
    `canonical_dataset_publications` every time. Retention belongs to ticket
    110's state machine (M3 ruling 2); nothing here deletes.
    """

    __tablename__ = "import_attempts"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('accepted','duplicate','refused','unsupported')",
            name="status_closed",
        ),
        sa.CheckConstraint(
            "dataset_id IS NULL OR status IN ('accepted','duplicate')",
            name="dataset_only_when_published",
        ),
        sa.CheckConstraint(
            "(dataset_name IS NULL AND dataset_version IS NULL "
            "AND source_revision_kind IS NULL AND source_revision_value IS NULL) OR "
            "(dataset_name IS NOT NULL AND dataset_version IS NOT NULL "
            "AND source_revision_kind IS NOT NULL "
            "AND source_revision_value IS NOT NULL)",
            name="identity_all_or_nothing",
        ),
        sa.CheckConstraint(
            "task_total >= 0 AND app_total >= 0 AND private_app_total >= 0 "
            "AND private_app_total <= app_total",
            name="totals_coherent",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(diagnostics) = 'array'", name="diagnostics_array"
        ),
        digest_check("manifest_digest"),
        sa.Index("ix_import_attempts_manifest_digest", "manifest_digest"),
    )

    attempt_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    format_version: Mapped[str | None] = mapped_column(sa.Text)
    dataset_name: Mapped[str | None] = mapped_column(sa.Text)
    dataset_version: Mapped[str | None] = mapped_column(sa.Text)
    source_revision_kind: Mapped[str | None] = mapped_column(sa.Text)
    source_revision_value: Mapped[str | None] = mapped_column(sa.Text)
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
    )
    task_total: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    app_total: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    private_app_total: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    diagnostics: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()
```

`ondelete="RESTRICT"` on `dataset_id` is intentional: an attempt row pins the publication it names, so a dataset cannot be deleted out from under its own receipt. M2's downgrade already refuses while publications exist, and retention is ticket 110's problem to solve for both.

- [ ] **Step 4: Add the migration with the raw triggers**

Create revision `116b1c2d3e4f` with `down_revision = "116a1b2c3d4e"`, mirroring every ORM column and constraint above, then create these complete trigger functions after the tables:

```sql
CREATE FUNCTION validate_canonical_app_binding_exclusive() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM canonical_dataset_components reviewed
      JOIN canonical_dataset_private_components private
        ON private.dataset_id = reviewed.dataset_id
       AND private.app_identity = reviewed.app_identity
     WHERE reviewed.dataset_id = NEW.dataset_id
       AND reviewed.app_identity = NEW.app_identity
  ) THEN
    RAISE EXCEPTION
      'app identity must bind to exactly one of reviewed or private components'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER trg_canonical_app_binding_reviewed
AFTER INSERT OR UPDATE ON canonical_dataset_components
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_app_binding_exclusive();
CREATE CONSTRAINT TRIGGER trg_canonical_app_binding_private
AFTER INSERT OR UPDATE ON canonical_dataset_private_components
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_app_binding_exclusive();

CREATE FUNCTION validate_canonical_task_app_binding() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  target_dataset uuid;
  unbound text;
BEGIN
  target_dataset := CASE
    WHEN TG_OP = 'DELETE' THEN OLD.dataset_id ELSE NEW.dataset_id
  END;
  SELECT string_agg(DISTINCT referenced.app_identity, ',')
    INTO unbound
    FROM (
      SELECT unnest(member.app_identities) AS app_identity
        FROM canonical_dataset_tasks member
       WHERE member.dataset_id = target_dataset
    ) referenced
   WHERE 1 <> (
     SELECT count(*) FROM (
       SELECT 1 FROM canonical_dataset_components reviewed
        WHERE reviewed.dataset_id = target_dataset
          AND reviewed.app_identity = referenced.app_identity
       UNION ALL
       SELECT 1 FROM canonical_dataset_private_components private
        WHERE private.dataset_id = target_dataset
          AND private.app_identity = referenced.app_identity
     ) bindings
   );
  IF unbound IS NOT NULL THEN
    RAISE EXCEPTION
      'task app identities must each bind one component in this dataset: %',
      unbound
      USING ERRCODE = '23514';
  END IF;
  RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END $$;
CREATE CONSTRAINT TRIGGER trg_canonical_task_app_binding_tasks
AFTER INSERT OR UPDATE ON canonical_dataset_tasks
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_task_app_binding();
CREATE CONSTRAINT TRIGGER trg_canonical_task_app_binding_reviewed
AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_components
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_task_app_binding();
CREATE CONSTRAINT TRIGGER trg_canonical_task_app_binding_private
AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_private_components
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_task_app_binding();

CREATE FUNCTION forbid_import_attempt_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'import_attempts is append-only'
    USING ERRCODE = '23514';
END $$;
CREATE TRIGGER trg_import_attempts_append_only_row
BEFORE UPDATE OR DELETE ON import_attempts
FOR EACH ROW EXECUTE FUNCTION forbid_import_attempt_mutation();
CREATE TRIGGER trg_import_attempts_append_only_truncate
BEFORE TRUNCATE ON import_attempts
FOR EACH STATEMENT EXECUTE FUNCTION forbid_import_attempt_mutation();
```

The row trigger is `BEFORE`, not a constraint trigger, because a deferred refusal to delete would fire at commit and be attributed to whatever statement ended the transaction. The `TRUNCATE` statement trigger is separate because `TRUNCATE` does not fire row triggers — without it, "append-only" would have a hole exactly the size of the fastest way to empty a table.

The downgrade must first raise `cannot downgrade: import attempts exist` when `import_attempts` is nonempty and `cannot downgrade: private dataset apps exist` when `dataset_private_apps` is nonempty; otherwise it drops the two append-only triggers, the five binding triggers, all three functions, and the five tables in reverse dependency order. It must not alter any M2 table, constraint, or trigger.

- [ ] **Step 5: Write direct-SQL tests for every load-bearing new constraint**

Extend `test_harbor_dataset_constraints.py`'s existing fixture helper so it can insert a private app, its children, and a private binding, then parameterize the mutations the same way M2 does:

```python
@pytest.mark.parametrize(
    "case",
    [
        "private_app_stateful_without_seed",
        "private_app_stateful_without_dump",
        "private_app_empty_install_lines",
        "private_app_bad_source_commit",
        "private_app_http_repo_url",
        "private_app_stdio_with_url",
        "private_app_identical_digests",
        "private_component_wrong_digest",
        "private_component_unknown_app",
        "binding_in_both_component_tables",
        "task_app_identity_unbound",
        "attempt_status_open",
        "attempt_dataset_on_refused",
        "attempt_private_exceeds_app_total",
        "attempt_diagnostics_not_array",
    ],
)
async def test_raw_sql_rejects_malformed_private_app_publication(
    session: AsyncSession, users: dict[str, str], case: str
) -> None:
    fixture = await insert_valid_private_projection(session, users["admin"])

    with pytest.raises(sa.exc.IntegrityError) as caught:
        async with session.begin_nested():
            await apply_invalid_private_mutation(session, fixture, case)
            await session.flush()
            await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    assert caught.value.orig.sqlstate in {"23503", "23505", "23514"}


@pytest.mark.parametrize("statement", ["update", "delete"])
async def test_import_attempts_refuse_mutation(
    session: AsyncSession, users: dict[str, str], statement: str
) -> None:
    fixture = await insert_valid_private_projection(session, users["admin"])
    sql = {
        "update": "UPDATE import_attempts SET status = 'accepted' "
        "WHERE attempt_id = :attempt_id",
        "delete": "DELETE FROM import_attempts WHERE attempt_id = :attempt_id",
    }[statement]

    with pytest.raises(sa.exc.DBAPIError) as caught:
        async with session.begin_nested():
            await session.execute(sa.text(sql), {"attempt_id": fixture.attempt_id})

    assert "append-only" in str(caught.value.orig)


async def test_same_private_slug_in_two_datasets_coexists(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """The unknown-app contract's coexistence clause, at the schema level.

    Two datasets may each carry a private app at the same slug because the
    key is `(dataset_id, app_identity)` -- there is no global slug uniqueness
    to collide with, which is exactly what keeps ticket 113's global
    `catalog_apps.slug` uniqueness untouched.
    """
    first = await insert_valid_private_projection(session, users["admin"])
    second = await insert_valid_private_projection(
        session, users["admin"], suffix="second"
    )

    assert first.dataset_id != second.dataset_id
    assert first.app_slug == second.app_slug
```

Define `PrivateSqlFixture`, `insert_valid_private_projection`, and `apply_invalid_private_mutation` above the tests in the same file. Each mutation issues one explicit SQL statement for its named case; the helper raises `AssertionError(case)` for any unrecognized case so a misspelling cannot silently pass. `insert_valid_private_projection` builds on M2's existing `insert_valid_canonical_projection` rather than reimplementing the publication/task/user setup.

- [ ] **Step 6: Run schema tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_migrations.py -q
```

Expected: all selected tests pass; Alembic reports one head, `116b1c2d3e4f`, and `test_schema_matches_models` agrees the migration and the ORM describe the same schema.

- [ ] **Step 7: Commit the schema slice**

```bash
git add services/api/migrations/versions/20260825_0200_116_private_apps_and_import_attempts.py services/api/src/ge_api/db/tables/dataset_private_apps.py services/api/src/ge_api/db/tables/canonical_datasets.py services/api/src/ge_api/db/tables/__init__.py services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_migrations.py
git commit -m "feat(api): add private dataset app and import attempt schema"
```

---

### Task 2: Resolve unknown apps to a private plan in the read-only preflight

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Modify: `services/api/tests/harbor_dataset_test_support.py`
- Modify: `services/api/tests/test_harbor_dataset_apps.py`

- [ ] **Step 1: Build the two-app fixture and write the failing preflight tests**

Add `write_private_app_fixture` to the test support module, beside `write_acceptance_fixture`. It produces the M1 dataset carrying **two** apps: the existing reviewed `secret-app`, and one unknown-but-complete `private-app` that is stateful, declares two tools (one destructive), two credentials, a seed blob, and a dump contract. Both component trees are real bytes; every derived digest is recomputed from disk with the module's existing `_tree_entries`/`_tree_resources`/`directory_digest` helpers rather than hand-written, so the fixture cannot drift from what `_validate_component_snapshot` re-derives.

```python
PRIVATE_SLUG = "private-app"
PRIVATE_VERSION = "2.1.0"
PRIVATE_PATH = f"components/{PRIVATE_SLUG}"


def _private_app_record(root: Path) -> dict[str, Any]:
    """One unknown app whose every field is observed, not synthesized."""
    component_root = root / PRIVATE_PATH
    component_root.mkdir(parents=True)
    payload = b"ticket116 private component fixture\n"
    (component_root / "server.py").write_bytes(payload)
    seed = b"ticket116 private seed world\n"
    seed_digest = _write_object(root, seed)
    entries = _tree_entries(component_root)
    for entry in entries:
        if entry.digest is not None:
            _write_object(root, (component_root / entry.path).read_bytes())
    layer_bytes = encode_layer_manifest(entries)
    layer_digest = _write_object(root, layer_bytes)
    return {
        "component": {
            "digest": directory_digest(component_root),
            "kind": "catalog_app",
            "layer_manifest_digest": layer_digest,
            "path": PRIVATE_PATH,
            "resources": _tree_resources(entries),
        },
        "definition": {
            "args": ["--serve"],
            "command": "private-app",
            "credentials": [
                {
                    "description": "Upstream API key",
                    "env_var": "PRIVATE_APP_API_KEY",
                    "required": True,
                    "third_party_api": True,
                },
                {
                    "description": "Optional debug endpoint",
                    "env_var": "PRIVATE_APP_DEBUG_URL",
                    "required": False,
                    "third_party_api": False,
                },
            ],
            "description": "Ticket 116 unknown app fixture",
            "image_ref": "example.invalid/private-app@sha256:" + "2" * 64,
            "install_lines": ["uv sync --all-extras"],
            "is_stateful": True,
            "license_expression": "Apache-2.0",
            "name": "Private App",
            "seed_data_digest": seed_digest,
            "source_commit": "3" * 40,
            "source_repo_url": "https://example.invalid/private-app.git",
            "state_dump_command": "private-app dump",
            "state_dump_path": "/tmp/private-app.tar.gz",
            "tools": [
                {
                    "description": "Delete one record",
                    "is_destructive": True,
                    "name": "delete_record",
                },
                {
                    "description": "Read one record",
                    "is_destructive": False,
                    "name": "read_record",
                },
            ],
            "transport": "stdio",
            "url": None,
        },
        "identity": PRIVATE_SLUG,
        "slug": PRIVATE_SLUG,
        "version": PRIVATE_VERSION,
    }


def write_private_app_fixture(root: Path) -> CanonicalFixture:
    """The reviewed-app fixture plus one unknown-but-complete app.

    Two apps rather than one on purpose: the reviewed and private branches
    have to be exercised by a single publication, because the thing worth
    proving is that one dataset can depend on both at once and that the two
    bindings land in different tables.
    """
    write_acceptance_fixture(root)
    document = _read_manifest(root)
    private = _private_app_record(root)
    document["apps"] = sorted(
        [*document["apps"], private], key=lambda item: item["identity"]
    )
    document["tasks"][0]["app_identities"] = sorted(
        item["identity"] for item in document["apps"]
    )
    seen = {item["digest"] for item in document["objects"]}
    for path in sorted((root / "objects/sha256").rglob("*")):
        if not path.is_file() or _sha256(path.read_bytes()) in seen:
            continue
        payload = path.read_bytes()
        digest = _sha256(payload)
        seen.add(digest)
        document["objects"].append(
            {
                "content_type": (
                    "application/vnd.ge.layer-manifest+json"
                    if digest == private["component"]["layer_manifest_digest"]
                    else None
                ),
                "digest": digest,
                "kind": (
                    "layered_manifest"
                    if digest == private["component"]["layer_manifest_digest"]
                    else "blob"
                ),
                "size_bytes": len(payload),
            }
        )
    document["objects"].sort(key=lambda item: item["digest"])
    return CanonicalFixture(root=root, manifest_digest=_write_manifest(root, document))


@pytest.fixture
def canonical_private_app_fixture(tmp_path: Path) -> CanonicalFixture:
    return write_private_app_fixture(tmp_path / "dataset-private")


@pytest.fixture
async def canonical_private_app_import(
    canonical_private_app_fixture: CanonicalFixture, tmp_path: Path
) -> ValidatedDatasetImport:
    return await validated_import(
        canonical_private_app_fixture, tmp_path / "keep-private"
    )
```

Then add the preflight tests to `test_harbor_dataset_apps.py`, and **delete the `("unknown", "unsupported", "unsupported_app_definition")` row** from `test_component_resolution_refuses_before_upload`'s parametrization — that case is no longer a refusal, and leaving it would assert the behavior M3 exists to change:

```python
async def test_unknown_slug_resolves_to_a_private_plan_before_any_write(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
) -> None:
    reviewed_record = next(
        item.record
        for item in canonical_private_app_import.components
        if item.record.slug == COMPONENT_SLUG
    )
    approved = await insert_reviewed_component(
        session,
        users["admin"],
        reviewed_record,
        app_state=SecurityReviewState.APPROVED,
        component_state=SecurityReviewState.APPROVED,
    )
    storage = RecordingStorage(valid_storage())
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    precheck = await publisher.precheck(canonical_private_app_import)

    assert precheck.duplicate is False
    assert [item.app_identity for item in precheck.components] == [COMPONENT_SLUG]
    assert precheck.components[0].component_id == approved.component_id
    assert [item.record.identity for item in precheck.private_apps] == [PRIVATE_SLUG]
    assert storage.calls == []


@pytest.mark.parametrize(
    "case",
    ["stateful_without_seed", "seed_digest_not_declared"],
)
async def test_incomplete_unknown_app_is_still_unsupported(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    case: str,
) -> None:
    """M1 refuses install-line, commit, and dump gaps; this is the residue.

    Nothing here is synthesized to make the app importable. An unknown app
    whose seed bytes the dataset does not actually contain is refused, and a
    curator supplies the real values before it can be proposed again. An
    empty `tools` list is deliberately absent from this matrix: it is a
    complete proposal, not an incomplete one.
    """
    incomplete = degrade_private_app(canonical_private_app_import, case)
    storage = RecordingStorage(valid_storage())
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    with pytest.raises(PublicationRefused) as caught:
        await publisher.precheck(incomplete)

    assert caught.value.status == "unsupported"
    assert caught.value.code == "unsupported_app_definition"
    assert storage.calls == []
    assert await canonical_publication_count(session) == 0


async def test_conflicting_private_app_identity_is_refused(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
) -> None:
    """A slug the shared catalog owns never becomes a private app.

    The catalog holds `private-app` at a different version and a different
    component digest, so the manifest's proposal is a second definition of a
    name the reviewed catalog governs. Registering it privately would put an
    unreviewed definition of a reviewed name into the same dataset a task
    resolves against -- the shadowing the unknown-app contract forbids -- so
    it takes the reviewed path and is refused there.
    """
    private_record = next(
        item.record
        for item in canonical_private_app_import.components
        if item.record.slug == PRIVATE_SLUG
    )
    await insert_reviewed_component(
        session,
        users["admin"],
        private_record,
        app_state=SecurityReviewState.APPROVED,
        component_state=SecurityReviewState.APPROVED,
        digest="sha256:" + "9" * 64,
    )
    storage = RecordingStorage(valid_storage())
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    with pytest.raises(PublicationRefused) as caught:
        await publisher.precheck(canonical_private_app_import)

    assert caught.value.status == "unsupported"
    assert caught.value.code == "unsupported_app_definition"
    assert storage.calls == []
    assert await private_app_count(session) == 0
```

`degrade_private_app` and `private_app_count` go in the test support module. `degrade_private_app` rebuilds one `ValidatedDatasetImport` with a mutated `AppDefinition` through `model_copy(update=...)`; it never edits the manifest bytes, because these three gaps are publisher-level questions that a manifest edit would turn into an M1 parse failure instead.

- [ ] **Step 2: Run app tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 2
uv run pytest services/api/tests/test_harbor_dataset_apps.py -q
```

Expected: `test_unknown_slug_resolves_to_a_private_plan_before_any_write` fails with `AttributeError: 'PublicationPrecheck' object has no attribute 'private_apps'`, and `test_conflicting_private_app_identity_is_refused` currently passes for the wrong reason (M2 refuses every unknown app). Do not proceed unless the `private_apps` attribute error is the observed failure.

- [ ] **Step 3: Add the private plan, the completeness gate, and the resolution branch**

Add these definitions immediately after `ResolvedComponent` in `harbor_dataset_publish.py`:

```python
@dataclass(frozen=True, slots=True)
class PrivateAppPlan:
    """One manifest app the shared catalog does not own, ready to register.

    Carries the whole `AppRecord` rather than a flattened projection because
    every field the private tables store is a field M1 already validated;
    re-listing them here would be a second place for the two to disagree.
    """

    record: AppRecord


@dataclass(frozen=True, slots=True)
class PublicationPrecheck:
    duplicate: bool
    components: tuple[ResolvedComponent, ...]
    private_apps: tuple[PrivateAppPlan, ...] = ()
    dataset_id: UUID | None = None


def private_app_completeness_gap(
    record: AppRecord, declared_digests: frozenset[str]
) -> str | None:
    """Name the field that stops this unknown app being registrable, or None.

    M1 already refuses an app with no `install_lines`, without a 40-hex
    `source_commit`, without a dump contract while stateful, or sharing an
    identity with another app in the same manifest. This is what is left that
    only the publisher can see, and each check names a field the corpus survey
    found absent (proof `116-harbor-dataset-import.md:126-129`). Nothing is
    filled in: a gap is a refusal, and a curator supplies the real value.

    An empty `tools` list is *not* a gap: resources-only MCP servers are
    legitimate, and the destructive-tool review applies to the tools an app
    declares. V1 requires the key to be present, so an empty list is a stated
    fact rather than a missing field.
    """
    definition = record.definition
    if definition.is_stateful and definition.seed_data_digest is None:
        return "seed_data_digest"
    if (
        definition.seed_data_digest is not None
        and definition.seed_data_digest not in declared_digests
    ):
        return "seed_data_digest_undeclared"
    return None
```

Replace the body of `_classify_locked`'s component loop with a call to `_resolve_app_locked`, which keeps M2's reviewed query byte-for-byte and adds only the ownership question in front of it:

```python
async def _resolve_app_locked(
    session: AsyncSession,
    record: AppRecord,
    declared_digests: frozenset[str],
) -> ResolvedComponent | PrivateAppPlan:
    """Bind one manifest app to a reviewed component, or plan it as private.

    The first question is ownership of the *name*, asked with no version,
    review-state, or component predicate: `catalog_apps.slug` is globally
    unique (ticket 113), so a row at this slug means the shared catalog
    governs this app and the reviewed path is the only path. Anything else --
    an unapproved app, a superseded component, a drifted component name -- is
    a reviewed app in an unusable state, and letting it fall through to a
    private registration would be an import routing around a security review
    by declaring the bytes the reviewer refused.
    """
    catalog_owns_slug = await session.scalar(
        sa.select(sa.literal(True))
        .where(sa.exists().where(CatalogApp.slug == record.slug))
        .limit(1)
    )
    if not catalog_owns_slug:
        if private_app_completeness_gap(record, declared_digests) is not None:
            raise PublicationRefused(
                "unsupported_app_definition", status="unsupported", kind="app"
            )
        return PrivateAppPlan(record=record)
    candidates = (
        await session.execute(
            sa.select(RegistryComponent, CatalogApp)
            .join(CatalogApp, CatalogApp.app_id == RegistryComponent.app_id)
            .where(
                CatalogApp.slug == record.slug,
                CatalogApp.version == record.version,
                RegistryComponent.name == record.slug,
                RegistryComponent.version == record.version,
            )
        )
    ).all()
    active = [
        candidate
        for candidate, catalog_app in candidates
        if catalog_app.review_state is SecurityReviewState.APPROVED
        and candidate.kind is ComponentKind.CATALOG_APP
        and candidate.review_state is SecurityReviewState.APPROVED
        and candidate.superseded_by_component_id is None
    ]
    if not candidates or not active:
        raise PublicationRefused(
            "unsupported_app_definition", status="unsupported", kind="app"
        )
    matching = [
        candidate for candidate in active if candidate.digest == record.component.digest
    ]
    if len(matching) != 1:
        raise PublicationRefused("reviewed_component_conflict", kind="app")
    component = matching[0]
    return ResolvedComponent(
        app_identity=record.identity,
        app_slug=record.slug,
        app_version=record.version,
        component_id=component.component_id,
        component_digest=component.digest,
        layer_manifest_digest=record.component.layer_manifest_digest,
    )
```

In `_classify_locked`, set `publication.dataset_id` on the duplicate return so the durable row can name the publication it replayed, derive `declared_digests` once, and sort both output tuples by app identity:

```python
if publication is not None:
    if publication.manifest_digest == validated.manifest_digest:
        return PublicationPrecheck(
            duplicate=True, components=(), dataset_id=publication.dataset_id
        )
    raise PublicationRefused("identity_conflict")

...

declared_digests = frozenset(item.digest for item in validated.manifest.objects)
resolved: list[ResolvedComponent] = []
private: list[PrivateAppPlan] = []
for entry in sorted(validated.components, key=lambda value: value.record.identity):
    binding = await _resolve_app_locked(session, entry.record, declared_digests)
    if isinstance(binding, PrivateAppPlan):
        private.append(binding)
    else:
        resolved.append(binding)
return PublicationPrecheck(
    duplicate=False, components=tuple(resolved), private_apps=tuple(private)
)
```

Import `AppRecord` from `harbor_dataset_import` alongside the existing imports. Do not change the reviewed query's predicates, the order of the review-state checks, or the two refusal codes — the point of this task is that a catalog-known app reaches exactly the outcome it reached on the merged M2 base.

- [ ] **Step 4: Run app tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_apps.py -q
```

Expected: all selected tests pass. The seven remaining reviewed refusal cases still produce their M2 status/code, an unknown slug produces a `PrivateAppPlan`, an incomplete unknown app is still `unsupported_app_definition`, and every refusal happens with `storage.calls == []`.

- [ ] **Step 5: Commit the resolution branch**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/tests/harbor_dataset_test_support.py services/api/tests/test_harbor_dataset_apps.py
git commit -m "feat(api): resolve unknown manifest apps to private plans"
```

---

### Task 3: Upload every component tree by identity rather than by resolution

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Modify: `services/api/tests/test_harbor_dataset_import.py`

- [ ] **Step 1: Write the failing upload test**

```python
async def test_upload_verifies_reviewed_and_private_component_receipts(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """Both component trees go to CAS through the identical path.

    A private component is not a lesser object: its bytes are content-
    addressed and its receipt is checked against the manifest's declared
    layer digest exactly like a reviewed one, because the dataset's tasks
    will materialize from it.
    """
    storage = RecordingStorage(valid_storage())
    publisher = publisher_for_session(session, users["admin"], storage=storage)
    precheck = await publisher.precheck(canonical_private_app_import)

    uploaded = await publisher.upload(canonical_private_app_import, precheck)

    assert storage.calls == [
        "put_bytes",
        "put_dir_layered",
        "put_dir_layered",
        "put_dir_layered",
    ] + ["put_file"] * len(canonical_private_app_import.objects)
    assert [item.app_identity for item in uploaded.components] == [
        PRIVATE_SLUG,
        COMPONENT_SLUG,
    ]
    assert [item.layer_manifest_digest for item in uploaded.components] == [
        entry.record.component.layer_manifest_digest
        for entry in sorted(
            canonical_private_app_import.components,
            key=lambda value: value.record.identity,
        )
    ]
```

- [ ] **Step 2: Run the test to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 3
uv run pytest services/api/tests/test_harbor_dataset_import.py -q -k 'reviewed_and_private_component_receipts'
```

Expected: FAIL with `KeyError: 'private-app'` from `resolved_by_identity[entry.record.identity]` inside `upload` — the M2 receipt record is keyed on a resolution that no longer exists for every app.

- [ ] **Step 3: Key the receipt on identity and take the whole precheck**

Change `UploadedComponent` to carry the identity it is about, and change `upload`'s second parameter from `tuple[ResolvedComponent, ...]` to the whole `PublicationPrecheck`. Both are strict simplifications: `upload` never needed the resolution, only the identity to file the receipt under, and the caller already holds the precheck.

```python
@dataclass(frozen=True, slots=True)
class UploadedComponent:
    """One component tree in CAS, filed under the app identity that named it.

    Keyed on identity rather than on a `ResolvedComponent` because reviewed
    and private apps upload through the same call and differ only in which
    table their binding lands in. A receipt that knew which kind it was would
    be carrying a distinction the upload phase does not make.
    """

    app_identity: str
    layer_manifest_digest: str
```

In `upload`, delete the `resolved_by_identity` map and the `resolved` parameter's only use, and build the receipt from the entry itself:

```python
uploaded_components.append(
    UploadedComponent(
        app_identity=entry.record.identity,
        layer_manifest_digest=component_receipt.digest,
    )
)
```

Update `publish`'s call site to `await self.upload(validated, initial)` and the signature to `async def upload(self, validated: ValidatedDatasetImport, precheck: PublicationPrecheck) -> UploadedDataset`. `precheck` is unused in the body today and is kept in the signature so the phase boundary stays explicit and a later task cannot reorder the two; mark it `del precheck` at the top with the one-line reason, exactly as `RejectingDatasetPublisher.publish` does with its argument.

- [ ] **Step 4: Run upload and M2 regression tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_apps.py -q
```

Expected: all selected tests pass, including M2's `test_manifest_task_component_upload_receipts_equal_declarations` and every wrong-receipt and storage-failure case, unchanged.

- [ ] **Step 5: Commit the upload seam**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/tests/test_harbor_dataset_import.py
git commit -m "refactor(api): key component receipts on app identity"
```

---

### Task 4: Write the private aggregate in the one publication transaction

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Modify: `services/api/tests/harbor_dataset_test_support.py`
- Modify: `services/api/tests/test_harbor_dataset_apps.py`

- [ ] **Step 1: Write the ticket-named projection tests**

Add `PrivateProjection`, `read_private_projection`, and `shared_catalog_row_counts` to the test support module, reading through Core selects over the mapped tables so server defaults and timestamps are part of what is compared, the same way `snapshot_publication_rows` already does. Then add to `test_harbor_dataset_apps.py`:

```python
async def test_unknown_app_auto_registers_private_and_dataset_bound(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    storage = valid_storage()
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    report = await publisher.publish(canonical_private_app_import)

    assert report.status == "accepted"
    assert report.app_total == 2
    assert report.private_app_total == 1
    projection = await read_canonical_projection(
        session, report.dataset_identity, storage
    )
    private = await read_private_projection(session, projection.publication.dataset_id)
    record = next(
        item.record
        for item in canonical_private_app_import.components
        if item.record.slug == PRIVATE_SLUG
    )
    assert [item.app_identity for item in private.apps] == [PRIVATE_SLUG]
    assert private.apps[0].dataset_id == projection.publication.dataset_id
    assert private.apps[0].component_digest == record.component.digest
    assert private.apps[0].layer_manifest_digest == (
        record.component.layer_manifest_digest
    )
    assert [item.app_identity for item in private.components] == [PRIVATE_SLUG]
    assert [item.app_identity for item in projection.components] == [COMPONENT_SLUG]
    assert projection.tasks[0].app_identities == sorted([COMPONENT_SLUG, PRIVATE_SLUG])


async def test_unknown_app_cannot_set_shared_visibility(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """The private app leaves no trace anywhere a catalog reader looks.

    Counted rather than filtered: an assertion that the private slug is
    absent from `catalog_apps` would still pass against a publisher that
    wrote it under a different slug. Comparing the whole shared-catalog row
    census before and after leaves nowhere for a stray write to hide.
    """
    before = await shared_catalog_row_counts(session)
    publisher = publisher_for_session(session, users["admin"])

    report = await publisher.publish(canonical_private_app_import)

    assert report.status == "accepted"
    assert await shared_catalog_row_counts(session) == before
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(CatalogApp)
            .where(CatalogApp.slug == PRIVATE_SLUG)
        )
    ) == 0


async def test_private_app_records_tools_credentials_state_and_dump_contract(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    storage = valid_storage()
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    report = await publisher.publish(canonical_private_app_import)

    projection = await read_canonical_projection(
        session, report.dataset_identity, storage
    )
    private = await read_private_projection(session, projection.publication.dataset_id)
    definition = next(
        item.record.definition
        for item in canonical_private_app_import.components
        if item.record.slug == PRIVATE_SLUG
    )
    row = private.apps[0]
    assert row.transport == definition.transport
    assert row.command == definition.command
    assert row.args == definition.args
    assert row.install_lines == definition.install_lines
    assert row.image_ref == definition.image_ref
    assert row.source_repo_url == definition.source_repo_url
    assert row.source_commit == definition.source_commit
    assert row.license_expression == definition.license_expression
    assert row.is_stateful is True
    assert row.seed_data_digest == definition.seed_data_digest
    assert row.state_dump_command == definition.state_dump_command
    assert row.state_dump_path == definition.state_dump_path
    assert [(item.name, item.is_destructive) for item in private.tools] == [
        (tool.name, tool.is_destructive)
        for tool in sorted(definition.tools, key=lambda value: value.name)
    ]
    assert [
        (item.env_var, item.required, item.third_party_api)
        for item in private.credentials
    ] == [
        (item.env_var, item.required, item.third_party_api)
        for item in sorted(definition.credentials, key=lambda value: value.env_var)
    ]


async def test_credential_values_are_never_imported(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """Names and requirements land; there is no column for anything else.

    Two independent proofs, because either alone is weak: the credential
    table's column set has no value-shaped column at all, and a full-text
    sweep of every text and JSON column the publication wrote finds no
    canary. The first says a value cannot be stored; the second says none
    leaked into a diagnostic, a payload, or a provenance blob on the way.
    """
    publisher = publisher_for_session(session, users["admin"])

    report = await publisher.publish(canonical_private_app_import)

    assert report.status == "accepted"
    assert {
        column.name for column in DatasetPrivateAppCredential.__table__.columns
    } == {
        "dataset_id",
        "app_identity",
        "env_var",
        "description",
        "required",
        "third_party_api",
    }
    leaked = await scan_publication_text_for(session, CREDENTIAL_CANARIES)
    assert leaked == []
```

`CREDENTIAL_CANARIES` and `scan_publication_text_for` go in the test support module. The canaries reuse the exact strings M1's `_credential_guard` already scans for, so the two guards agree on what a leak looks like, and the scan reads every `text`/`jsonb` column of `dataset_private_apps`, its two children, `canonical_dataset_publications`, `canonical_dataset_tasks`, `datasets`, and `import_attempts`.

`reviewed_private_fixture_catalog` is a support fixture that seeds only the approved `secret-app` catalog prerequisite and nothing for `private-app`.

- [ ] **Step 2: Run the projection tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 4
uv run pytest services/api/tests/test_harbor_dataset_apps.py -q -k 'auto_registers_private or shared_visibility or records_tools_credentials or credential_values'
```

Expected: FAIL with `AssertionError: no private app rows for <dataset_id>` from `read_private_projection` — `_publish_locked` writes the reviewed binding and nothing else, so the publication succeeds and the private aggregate is empty.

- [ ] **Step 3: Write the private aggregate inside the publication transaction**

Add `_write_private_apps` above `_publish_locked` and call it between the component bindings and the memberships, so every row a task's `app_identities` will be checked against exists before the membership that references it. `_publish_locked` returns the `dataset_id` it created so the caller can record it on the attempt row.

```python
async def _write_private_apps(
    session: AsyncSession,
    dataset_id: UUID,
    plans: tuple[PrivateAppPlan, ...],
    uploaded_by_identity: dict[str, UploadedComponent],
    created_by: str,
) -> None:
    """Project each unknown app exactly as the manifest declared it.

    Every value is copied, none is derived: `is_destructive` in particular is
    imported as stated and never inferred from a tool's name, because a guess
    that happened to be right would still have skipped the review M3 ruling 3
    requires. The layer digest comes from the upload receipt rather than the
    manifest, so what the row promises is what storage confirmed.
    """
    for plan in plans:
        record = plan.record
        definition = record.definition
        session.add(
            DatasetPrivateApp(
                dataset_id=dataset_id,
                app_identity=record.identity,
                app_slug=record.slug,
                app_version=record.version,
                component_path=record.component.path,
                component_digest=record.component.digest,
                layer_manifest_digest=uploaded_by_identity[
                    record.identity
                ].layer_manifest_digest,
                name=definition.name,
                description=definition.description,
                source_repo_url=definition.source_repo_url,
                source_commit=definition.source_commit,
                license_expression=definition.license_expression,
                transport=definition.transport,
                command=definition.command,
                args=list(definition.args),
                url=definition.url,
                image_ref=definition.image_ref,
                install_lines=list(definition.install_lines),
                is_stateful=definition.is_stateful,
                seed_data_digest=definition.seed_data_digest,
                state_dump_command=definition.state_dump_command,
                state_dump_path=definition.state_dump_path,
                created_by=created_by,
            )
        )
    # Flushed before the children and the binding: neither declares an ORM
    # relationship to the app, so the unit of work has only table-level
    # foreign keys to sort by -- the same ordering hazard M2 hit between the
    # publication and its components.
    await session.flush()
    for plan in plans:
        record = plan.record
        for tool in record.definition.tools:
            session.add(
                DatasetPrivateAppTool(
                    dataset_id=dataset_id,
                    app_identity=record.identity,
                    name=tool.name,
                    description=tool.description,
                    is_destructive=tool.is_destructive,
                )
            )
        for credential in record.definition.credentials:
            session.add(
                DatasetPrivateAppCredential(
                    dataset_id=dataset_id,
                    app_identity=record.identity,
                    env_var=credential.env_var,
                    description=credential.description,
                    required=credential.required,
                    third_party_api=credential.third_party_api,
                )
            )
        session.add(
            CanonicalDatasetPrivateComponent(
                dataset_id=dataset_id,
                app_identity=record.identity,
                app_slug=record.slug,
                app_version=record.version,
                component_digest=record.component.digest,
                layer_manifest_digest=uploaded_by_identity[
                    record.identity
                ].layer_manifest_digest,
            )
        )
    await session.flush()
```

In `_publish_locked`, change the signature's `resolved: tuple[ResolvedComponent, ...]` to `precheck: PublicationPrecheck`, replace the `uploaded_by_identity` map's key derivation (the receipt now carries `app_identity` directly), write only the reviewed apps into `CanonicalDatasetComponent`, call `_write_private_apps` for the private plans, and return `dataset.dataset_id`. The existing `SET CONSTRAINTS ALL IMMEDIATE` at the end now also runs the two new binding triggers here, where a violation can be attributed, rather than at commit.

```python
uploaded_by_identity = {item.app_identity: item for item in uploaded.components}
resolved_by_identity = {item.app_identity: item for item in precheck.components}
for item in validated.components:
    if item.record.identity not in resolved_by_identity:
        continue
    component = resolved_by_identity[item.record.identity]
    ...
await session.flush()
await _write_private_apps(
    session,
    dataset.dataset_id,
    precheck.private_apps,
    uploaded_by_identity,
    self._principal.user_id,
)
```

Finally, give `_report` a `private_app_total` argument defaulting to `0` and pass `len(precheck.private_apps)` on the accepted and duplicate paths.

- [ ] **Step 4: Run the app and constraint suites to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_apps.py services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_harbor_dataset_import.py -q
```

Expected: all selected tests pass; the two-app publication writes one reviewed binding and one private binding, both binding triggers accept the result, and every M2 reviewed-only test still passes with `private_app_total == 0`.

- [ ] **Step 5: Commit the private projection**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/src/ge_api/services/harbor_dataset_import.py services/api/tests/harbor_dataset_test_support.py services/api/tests/test_harbor_dataset_apps.py
git commit -m "feat(api): register private dataset-bound apps on publication"
```

---

### Task 5: Prove binding exclusivity, task reachability, and cross-dataset coexistence

**Files:**
- Modify: `services/api/tests/test_harbor_dataset_apps.py`
- Modify: `services/api/tests/harbor_dataset_test_support.py`

- [ ] **Step 1: Write the binding tests**

```python
async def test_private_apps_are_reachable_only_from_their_own_dataset(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """116-D4 projection: a member task may reference it, nobody else can.

    The FK is to this publication's `dataset_id`, so the binding is not a
    convention a query has to remember -- there is no row shape that names a
    private app from outside the dataset that registered it.
    """
    publisher = publisher_for_session(session, users["admin"])
    report = await publisher.publish(canonical_private_app_import)
    other = await insert_unrelated_publication(session, users["admin"])

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.text(
                    "INSERT INTO canonical_dataset_private_components "
                    "(dataset_id, app_identity, app_slug, app_version, "
                    "component_digest, layer_manifest_digest) VALUES "
                    "(:dataset_id, :identity, :slug, :version, :digest, :layer)"
                ),
                {
                    "dataset_id": other,
                    "identity": PRIVATE_SLUG,
                    "slug": PRIVATE_SLUG,
                    "version": PRIVATE_VERSION,
                    "digest": "sha256:" + "4" * 64,
                    "layer": "sha256:" + "5" * 64,
                },
            )
            await session.flush()

    assert report.status == "accepted"


async def test_an_app_identity_cannot_bind_reviewed_and_private_at_once(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    publisher = publisher_for_session(session, users["admin"])
    report = await publisher.publish(canonical_private_app_import)
    projection_id = await dataset_id_for(session, report.dataset_identity)

    with pytest.raises(sa.exc.IntegrityError) as caught:
        async with session.begin_nested():
            await insert_reviewed_binding_for(
                session, users["admin"], projection_id, PRIVATE_SLUG
            )
            await session.flush()
            await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    assert caught.value.orig.sqlstate == "23514"


async def test_two_datasets_may_each_register_the_same_private_slug(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    renamed_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """Coexistence, which is only safe because neither is in the catalog.

    Ticket 113's `catalog_apps.slug` is globally unique and stays that way.
    These two rows do not compete for it because they are not in that table
    at all -- their key is `(dataset_id, app_identity)`, and each dataset
    resolves its own.
    """
    publisher = publisher_for_session(session, users["admin"])

    first = await publisher.publish(canonical_private_app_import)
    second = await publisher.publish(renamed_private_app_import)

    assert [first.status, second.status] == ["accepted", "accepted"]
    assert first.dataset_identity != second.dataset_identity
    assert await private_app_count(session, slug=PRIVATE_SLUG) == 2
```

`renamed_private_app_import` builds the private-app fixture over a dataset identity nobody owns, reusing `write_unique_fixture`'s rename machinery so the task bundle's own `task.toml` moves and every derived digest is recomputed.

- [ ] **Step 2: Run the binding tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 5
uv run pytest services/api/tests/test_harbor_dataset_apps.py -q -k 'reachable_only or bind_reviewed_and_private or same_private_slug'
```

Expected: `test_two_datasets_may_each_register_the_same_private_slug` fails on the missing `renamed_private_app_import` fixture; the other two must either pass (the schema already forbids what they attempt, which is the point of Task 1) or expose a real gap in the triggers. A collection error on the missing fixture alone does not satisfy this RED — add the fixture, then observe the remaining failures.

- [ ] **Step 3: Add the missing support and close any gap the tests expose**

Add `renamed_private_app_import`, `insert_unrelated_publication`, `insert_reviewed_binding_for`, `dataset_id_for`, and `private_app_count` to the test support module. If either binding test fails, the defect is in Task 1's trigger SQL, not in the service: fix the trigger with a migration edit, re-run Task 1's raw-SQL suite, and record the change.

- [ ] **Step 4: Run the full app and constraint suites to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_apps.py services/api/tests/test_harbor_dataset_constraints.py -q
```

Expected: all selected tests pass; a private app is unreachable from another dataset, an identity cannot be bound twice, and two datasets coexist at one private slug.

- [ ] **Step 5: Commit the binding proofs**

```bash
git add services/api/tests/test_harbor_dataset_apps.py services/api/tests/harbor_dataset_test_support.py services/api/migrations/versions/20260825_0200_116_private_apps_and_import_attempts.py
git commit -m "test(api): pin private and reviewed binding exclusivity"
```

Omit the migration path from `git add` if Step 3 required no trigger change.

---

### Task 6: Persist one durable attempt per terminal report

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Create: `services/api/tests/test_harbor_dataset_reports.py`
- Modify: `services/api/tests/harbor_dataset_test_support.py`

- [ ] **Step 1: Write the terminal-coverage and no-row tests**

```python
@pytest.mark.parametrize(
    "case,expected_status,expected_code",
    [
        ("accepted", "accepted", None),
        ("duplicate", "duplicate", None),
        ("identity_conflict", "refused", "identity_conflict"),
        ("task_conflict", "refused", "task_identity_conflict"),
        ("unsupported_app", "unsupported", "unsupported_app_definition"),
        ("reviewed_conflict", "refused", "reviewed_component_conflict"),
        ("publication_conflict", "refused", "publication_conflict"),
    ],
)
async def test_every_terminal_report_writes_exactly_one_attempt(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
    case: str,
    expected_status: str,
    expected_code: str | None,
) -> None:
    """The durability contract, stated as a bijection.

    One row per returned report, no more and no fewer. A second row would
    make "how did this import end" ambiguous; a missing one would make the
    terminal state unreadable after the process exits, which is the whole
    of 116-C5.
    """
    scenario = await terminal_case(case)

    report = await scenario.publisher.publish(scenario.validated)

    attempts = await import_attempt_rows(session, report.manifest_digest)
    assert report.status == expected_status
    assert len(attempts) == 1
    assert attempts[0].status == expected_status
    assert attempts[0].task_total == report.task_total
    assert attempts[0].app_total == report.app_total
    assert attempts[0].private_app_total == report.private_app_total
    assert [item["code"] for item in attempts[0].diagnostics] == (
        [] if expected_code is None else [expected_code]
    )
    assert (attempts[0].dataset_id is not None) is (
        expected_status in {"accepted", "duplicate"}
    )


@pytest.mark.parametrize("case", ["storage_failure", "post_upload_db_failure"])
async def test_a_propagating_failure_writes_no_attempt(
    session: AsyncSession,
    users: dict[str, str],
    terminal_case: TerminalCaseFactory,
    case: str,
) -> None:
    """No report, no row -- the same edge M2 drew for its own vocabulary.

    A failure that propagates is a retry, not an outcome. Recording it would
    put a row in an append-only log describing an import that never reached
    a terminal state, which is worse than a gap because it reads as one.
    """
    scenario = await terminal_case(case)

    with pytest.raises((OSError, sa.exc.SQLAlchemyError)):
        await scenario.publisher.publish(scenario.validated)

    assert await import_attempt_rows(session, scenario.manifest_digest) == ()


async def test_cancellation_writes_no_attempt(
    session: AsyncSession,
    users: dict[str, str],
    canonical_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
) -> None:
    storage = BlockingVerifiedStorage(block_on_call=2)
    publisher = publisher_factory(storage)
    operation = asyncio.create_task(publisher.publish(canonical_import))
    await storage.blocked.wait()

    operation.cancel()
    storage.release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation

    assert await import_attempt_rows(session, canonical_import.manifest_digest) == ()


async def test_exact_replay_appends_a_duplicate_beside_the_accepted_row(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """The log is a receipt, not a memoization cache.

    The replay's `duplicate` is re-derived from
    `canonical_dataset_publications` under the publication's own locks, and
    then appended -- it is not read back out of this table. That keeps one
    idempotency mechanism in the system instead of two, and it means the log
    answers "what happened, and when" rather than "what would happen".
    """
    publisher = publisher_for_session(session, users["admin"])

    first = await publisher.publish(canonical_private_app_import)
    replay = await publisher.publish(canonical_private_app_import)

    attempts = await import_attempt_rows(session, first.manifest_digest)
    assert [first.status, replay.status] == ["accepted", "duplicate"]
    assert [item.status for item in attempts] == ["accepted", "duplicate"]
    assert len({item.dataset_id for item in attempts}) == 1
    assert attempts[0].private_app_total == 1
    assert attempts[0].created_at <= attempts[1].created_at
```

`TerminalCaseFactory` and `terminal_case` go in the test support module and reuse M2's existing `seed_component_case`, `seed_conflicting_task`, `WrongReceiptStorage`, `FailingStorage`, and `write_redescribed_fixture` rather than building new scenarios.

- [ ] **Step 2: Run the report tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 6
uv run pytest services/api/tests/test_harbor_dataset_reports.py -q
```

Expected: collection fails because `harbor_dataset_test_support` does not export `import_attempt_rows`, then — once that helper exists — every terminal case fails with `assert 0 == 1` because `publish` writes no attempt row at all.

- [ ] **Step 3: Add the durable writer and the read path**

Add these below `_report` in `harbor_dataset_publish.py`:

```python
@dataclass(frozen=True, slots=True)
class ImportAttemptRecord:
    """One durable attempt, read back from Postgres."""

    attempt_id: UUID
    manifest_digest: str
    status: str
    format_version: str | None
    dataset_identity: DatasetIdentity | None
    dataset_id: UUID | None
    task_total: int
    app_total: int
    private_app_total: int
    diagnostics: tuple[dict[str, str], ...]
    created_by: str
    created_at: datetime


def _record_attempt(
    session: AsyncSession,
    report: ImportReport,
    dataset_id: UUID | None,
    created_by: str,
) -> None:
    """Add the receipt for one terminal report to the caller's transaction.

    Takes a session rather than opening one, so an accepted publication and
    the row saying it was accepted share a commit: there is no window in
    which the dataset exists and its receipt does not, and a rollback takes
    both. The refusal paths call this inside their own short transaction for
    the same reason -- the row is the terminal state, not a note about it.
    """
    identity = report.dataset_identity
    session.add(
        ImportAttempt(
            manifest_digest=report.manifest_digest,
            status=report.status,
            format_version=report.format_version,
            dataset_name=None if identity is None else identity[0],
            dataset_version=None if identity is None else identity[1],
            source_revision_kind=None if identity is None else identity[2],
            source_revision_value=None if identity is None else identity[3],
            dataset_id=dataset_id,
            task_total=report.task_total,
            app_total=report.app_total,
            private_app_total=report.private_app_total,
            diagnostics=[
                {
                    "code": item.code,
                    "record_kind": item.record_kind,
                    "record_identity": item.record_identity,
                    "detail": item.detail,
                }
                for item in report.diagnostics
            ],
            created_by=created_by,
        )
    )


async def read_import_attempts(
    session: AsyncSession, manifest_digest: str
) -> tuple[ImportAttemptRecord, ...]:
    """Every terminal outcome recorded for one manifest, oldest first.

    Ordered by `(created_at, attempt_id)` rather than by `created_at` alone
    so two attempts inside the same statement timestamp still have a total
    order -- otherwise "the prior result" is whichever row the planner
    happened to emit first.
    """
    rows = await session.scalars(
        sa.select(ImportAttempt)
        .where(ImportAttempt.manifest_digest == manifest_digest)
        .order_by(ImportAttempt.created_at, ImportAttempt.attempt_id)
    )
    return tuple(
        ImportAttemptRecord(
            attempt_id=row.attempt_id,
            manifest_digest=row.manifest_digest,
            status=row.status,
            format_version=row.format_version,
            dataset_identity=(
                None
                if row.dataset_name is None
                else (
                    row.dataset_name,
                    row.dataset_version or "",
                    row.source_revision_kind or "",
                    row.source_revision_value or "",
                )
            ),
            dataset_id=row.dataset_id,
            task_total=row.task_total,
            app_total=row.app_total,
            private_app_total=row.private_app_total,
            diagnostics=tuple(row.diagnostics),
            created_by=row.created_by,
            created_at=row.created_at,
        )
        for row in rows
    )
```

Add `_record_terminal` to the publisher and rewrite `publish` so every return goes through a durable write:

```python
async def _record_terminal(
    self, report: ImportReport, dataset_id: UUID | None
) -> ImportReport:
    """Record a terminal state that happened outside a publication.

    Its own short transaction, and the report is returned only after it
    commits. Fail-closed on purpose: a refusal whose receipt could not be
    written is not a refusal an operator can read back later, and a caller
    told "refused" with nothing durable behind it has been given the one
    answer 116-C5 exists to prevent.
    """
    async with self._session_scope() as session:
        _record_attempt(session, report, dataset_id, self._principal.user_id)
    return report


async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
    try:
        initial = await self.precheck(validated)
        if initial.duplicate:
            return await self._record_terminal(
                self._report(validated, "duplicate"), initial.dataset_id
            )
        uploaded = await self.upload(validated, initial)
        await self._require_declared_objects_present(validated)
        async with self._session_scope() as session:
            await session.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
            await _lock_publication_identities(session, validated)
            final = await _classify_locked(session, validated)
            if final.duplicate:
                report = self._report(validated, "duplicate")
                dataset_id = final.dataset_id
            else:
                dataset_id = await self._publish_locked(
                    session, validated, uploaded, final
                )
                report = self._report(
                    validated,
                    "accepted",
                    private_app_total=len(final.private_apps),
                )
            _record_attempt(session, report, dataset_id, self._principal.user_id)
        return report
    except asyncio.CancelledError:
        raise
    except PublicationRefused as exc:
        return await self._record_terminal(
            self._report(
                validated,
                exc.status,
                ImportDiagnostic(
                    code=exc.code,
                    record_kind=exc.kind,
                    record_identity=exc.kind,
                    detail=f"dataset publication refused: {exc.code}",
                ),
            ),
            None,
        )
```

The `except PublicationRefused` arm is the only place a refusal returns, so every refusal — precheck, upload receipt, late `TaskIdentityInAuthoring` — reaches exactly one `_record_terminal`. Do not add a second write inside `_publish_locked`. Do not catch `BaseException`; cancellation and cleanup failure still propagate with no row.

- [ ] **Step 4: Run report and regression tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_reports.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_apps.py -q
```

Expected: all selected tests pass; every terminal report has exactly one row, every propagating failure and cancellation has none, and replay appends a `duplicate` beside the original `accepted`.

- [ ] **Step 5: Commit the durable report**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/tests/test_harbor_dataset_reports.py services/api/tests/harbor_dataset_test_support.py
git commit -m "feat(api): persist durable canonical import attempts"
```

---

### Task 7: Read attempts back through the CLI after the process is gone

**Files:**
- Modify: `services/api/src/ge_api/cli.py`
- Modify: `services/api/tests/test_harbor_dataset_import_cli.py`
- Modify: `services/api/tests/test_harbor_dataset_reports.py`

- [ ] **Step 1: Write the failing CLI and restart tests**

```python
async def test_dataset_attempts_prints_every_recorded_outcome(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = [
        _attempt_record("accepted", private_app_total=1),
        _attempt_record("duplicate", private_app_total=1),
    ]
    monkeypatch.setattr(cli, "session_scope", recording_session_scope({}))
    monkeypatch.setattr(cli, "read_import_attempts", _returning(recorded))
    args = cli.build_parser().parse_args(["dataset-attempts", MANIFEST_DIGEST])

    result = await cli._run_dataset_attempts(args)

    printed = capsys.readouterr().out.splitlines()
    assert result == 0
    assert len(printed) == 2
    assert printed[0].split()[1:5] == ["accepted", "1", "2", "1"]
    assert printed[1].split()[1] == "duplicate"


async def test_dataset_attempts_reports_an_unknown_digest(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "session_scope", recording_session_scope({}))
    monkeypatch.setattr(cli, "read_import_attempts", _returning([]))
    args = cli.build_parser().parse_args(["dataset-attempts", MANIFEST_DIGEST])

    result = await cli._run_dataset_attempts(args)

    assert result == 1
    assert capsys.readouterr().err.strip() == (
        f"no import attempts recorded for {MANIFEST_DIGEST}"
    )


async def test_dataset_attempts_takes_no_path_and_no_ingest_flags() -> None:
    """The read path shares no argument surface with the write path.

    `dataset` inherits the common ingest parser -- `--limit`,
    `--commit-every`, `--dry-run` -- and none of them mean anything to a
    query. Accepting them would advertise options that silently do nothing.
    """
    parser = cli.build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["dataset-attempts", MANIFEST_DIGEST, "--dry-run"])
```

And the C5 restart test in `test_harbor_dataset_reports.py`, which is the row the proof marks `BLOCKED_DURABILITY_RULING`:

```python
async def test_import_report_survives_process_restart(
    committed_private_publication: CommittedPublication,
) -> None:
    """116-C5: the terminal state outlives the process that produced it.

    A second engine over the same database, built after the publisher's own
    engine is disposed -- not a second session on the same connection, which
    would prove only that the row is visible to the transaction that wrote
    it. What an operator has the morning after an import is a new process
    and a manifest digest, and this is that.
    """
    await committed_private_publication.dispose()

    async with committed_private_publication.reopen() as session:
        attempts = await read_import_attempts(
            session, committed_private_publication.manifest_digest
        )

    assert [item.status for item in attempts] == ["accepted"]
    assert attempts[0].private_app_total == 1
    assert attempts[0].dataset_id == committed_private_publication.dataset_id
    assert attempts[0].created_by == "dev-admin"
```

`CommittedPublication` and `committed_private_publication` go in the test support module. Unlike the rest of the suite, this fixture commits to the unique run database through its own `async_sessionmaker` — the same pattern `test_z_harbor_dataset_concurrency.py` already uses — and never deletes what it wrote.

- [ ] **Step 2: Run the CLI and restart tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 7
uv run pytest services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_harbor_dataset_reports.py -q -k 'dataset_attempts or process_restart'
```

Expected: `parser.parse_args(["dataset-attempts", ...])` fails with `SystemExit: invalid choice: 'dataset-attempts'`, and `_run_dataset_attempts` does not exist.

- [ ] **Step 3: Add the read subcommand**

Add the subparser after the `job` parser in `build_parser`. Deliberately **not** `parents=[common]`: the common parser requires a `path` positional and carries `--limit`, `--dry-run`, and `--commit-every`, none of which a query has any use for.

```python
attempts = sub.add_parser(
    "dataset-attempts",
    help="Read the durable import attempts recorded for one manifest digest.",
)
attempts.add_argument(
    "manifest_digest",
    help="The sha256:<hex> digest of the canonical manifest to look up.",
)
```

Add the handler beside `_run_dataset`, and one dispatch arm in `_main` before the `dataset` arm:

```python
async def _run_dataset_attempts(args: argparse.Namespace) -> int:
    """Print what a canonical import did, after the process that did it exited.

    A read-only projection of `import_attempts` through the same importer
    module the write path uses -- no new HTTP route, and no second copy of
    the query (116-E1). One line per attempt, oldest first, so a replay reads
    as an event after the publication rather than as a correction to it.
    """
    async with session_scope() as session:
        attempts = await read_import_attempts(session, args.manifest_digest)
    if not attempts:
        print(
            f"no import attempts recorded for {args.manifest_digest}",
            file=sys.stderr,
        )
        return 1
    for attempt in attempts:
        print(
            attempt.created_at.isoformat(),
            attempt.status,
            attempt.task_total,
            attempt.app_total,
            attempt.private_app_total,
            attempt.dataset_id if attempt.dataset_id is not None else "-",
        )
        for diagnostic in attempt.diagnostics:
            print("   ", diagnostic["code"], diagnostic["record_identity"])
    return 0
```

Import `read_import_attempts` from `ge_api.services.harbor_dataset_publish` beside the existing `PostgresDatasetPublisher` import. In `_run_dataset`'s canonical branch, extend the summary line to `print(f"{canonical_report.status} {canonical_report.manifest_digest} apps={canonical_report.app_total} private={canonical_report.private_app_total}")` so the operator sees how many apps this import registered privately without a second command.

- [ ] **Step 4: Run CLI and report tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_harbor_dataset_reports.py -q
```

Expected: all selected tests pass; the subcommand prints one line per attempt, exits 1 on an unknown digest, refuses ingest flags, and a fresh engine reads back the accepted attempt.

- [ ] **Step 5: Commit the read path**

```bash
git add services/api/src/ge_api/cli.py services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_harbor_dataset_reports.py services/api/tests/harbor_dataset_test_support.py
git commit -m "feat(api): read canonical import attempts from the CLI"
```

---

### Task 8: Re-prove every M2 invariant against the widened publisher

**Files:**
- Modify: `services/api/tests/test_harbor_dataset_import.py`
- Modify: `services/api/tests/test_z_harbor_dataset_concurrency.py`

- [ ] **Step 1: Write the M2-invariant regression tests over the two-app fixture**

Every one of these passed on the merged M2 base with a reviewed-only dataset. They are re-asserted here over a dataset that also registers a private app, because that is the case the new code introduced and the one where a regression would hide.

```python
async def test_private_replay_changes_no_publication_row(
    canonical_private_app_importer: HarborDatasetImporter,
    private_location: ManifestLocation,
    private_manifest_digest: str,
    session: AsyncSession,
    recording_storage: RecordingStorage,
) -> None:
    first = await canonical_private_app_importer.import_harbor_dataset(
        private_location, private_manifest_digest
    )
    before = await snapshot_publication_rows(session, first.dataset_identity)
    private_before = await snapshot_private_rows(session, first.dataset_identity)
    calls_before = tuple(recording_storage.calls)

    replay = await canonical_private_app_importer.import_harbor_dataset(
        private_location, private_manifest_digest
    )

    assert [first.status, replay.status] == ["accepted", "duplicate"]
    assert await snapshot_publication_rows(session, first.dataset_identity) == before
    assert await snapshot_private_rows(session, first.dataset_identity) == (
        private_before
    )
    assert tuple(recording_storage.calls) == calls_before


async def test_private_publication_rolls_back_whole_on_late_failure(
    publisher_factory: PublisherFactory,
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_write = publisher_module._write_private_apps

    async def fail_after_private_flush(*args: object, **kwargs: object) -> None:
        await real_write(*args, **kwargs)
        raise sa.exc.SQLAlchemyError("injected private-app failure")

    monkeypatch.setattr(
        publisher_module, "_write_private_apps", fail_after_private_flush
    )
    publisher = publisher_factory(valid_storage())

    with pytest.raises(sa.exc.SQLAlchemyError, match="injected private-app failure"):
        await publisher.publish(canonical_private_app_import)

    assert await canonical_publication_count(session) == 0
    assert await private_app_count(session) == 0
    assert await imported_task_count(session) == 0
    assert (
        await import_attempt_rows(session, canonical_private_app_import.manifest_digest)
        == ()
    )


async def test_private_import_cleans_up_its_snapshots(
    canonical_private_app_importer: HarborDatasetImporter,
    private_location: ManifestLocation,
    private_manifest_digest: str,
    snapshot_parent: Path,
) -> None:
    """M2's importer-owned cleanup, over a two-component dataset."""
    report = await canonical_private_app_importer.import_harbor_dataset(
        private_location, private_manifest_digest
    )

    assert report.status == "accepted"
    assert list(snapshot_parent.iterdir()) == []


async def test_lock_order_is_unchanged_by_private_apps(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
    lock_recorder: LockRecorder,
) -> None:
    """Private identities take the same component lock reviewed ones take.

    No new key is introduced. `_lock_publication_identities` locks every
    entry in `validated.components`, and that has always been every manifest
    app -- so the deterministic order M2 established still holds with a
    private app in the set, and there is no second ordering to interleave
    with it.
    """
    publisher = publisher_for_session(session, users["admin"])

    await publisher.precheck(canonical_private_app_import)

    assert lock_recorder.keys == [
        f"ge:dataset:{DATASET_IDENTITY}",
        f"ge:legacy-dataset:{LEGACY_IDENTITY}",
        f"ge:task:{TASK_IDENTITY}",
        f"ge:component:{PRIVATE_SLUG}",
        f"ge:component:{COMPONENT_SLUG}",
    ]
```

And in `test_z_harbor_dataset_concurrency.py`, on independent connections against the unique run database:

```python
async def test_concurrent_private_imports_of_two_datasets_both_accept(
    concurrent_publishers: tuple[PostgresDatasetPublisher, PostgresDatasetPublisher],
    disjoint_private_imports: tuple[ValidatedDatasetImport, ValidatedDatasetImport],
) -> None:
    """Two datasets, one private slug, no contention -- proved, not assumed.

    The claim that justified adding no private-app lock is a claim about
    concurrency, so it is settled by a race rather than by reasoning.
    """
    reports = await asyncio.gather(
        concurrent_publishers[0].publish(disjoint_private_imports[0]),
        concurrent_publishers[1].publish(disjoint_private_imports[1]),
    )

    assert [report.status for report in reports] == ["accepted", "accepted"]
    assert all(report.private_app_total == 1 for report in reports)
    assert await committed_private_app_count(slug=PRIVATE_SLUG) == 2


async def test_concurrent_identical_private_imports_accept_once(
    concurrent_publishers: tuple[PostgresDatasetPublisher, PostgresDatasetPublisher],
    canonical_private_app_import: ValidatedDatasetImport,
) -> None:
    reports = await asyncio.gather(
        concurrent_publishers[0].publish(canonical_private_app_import),
        concurrent_publishers[1].publish(canonical_private_app_import),
    )

    assert sorted(report.status for report in reports) == ["accepted", "duplicate"]
    assert (
        await committed_private_app_count(
            identity=canonical_private_app_import.manifest_digest
        )
        == 1
    )
```

- [ ] **Step 2: Run the regression tests to verify RED or a clean pass**

Run:

```bash
set -o pipefail
p116_use_unique_db 8
uv run pytest services/api/tests/test_harbor_dataset_import.py services/api/tests/test_z_harbor_dataset_concurrency.py -q -k 'private'
```

Expected: collection fails on the missing fixtures (`canonical_private_app_importer`, `snapshot_private_rows`, `lock_recorder`, `disjoint_private_imports`, `committed_private_app_count`). Add them, rerun, and treat any remaining failure as a real defect in Tasks 2-6 rather than a test to relax.

- [ ] **Step 3: Add the missing fixtures and fix whatever the tests expose**

Add the fixtures and helpers to `harbor_dataset_test_support.py`, reusing `session_scope_for`, `RecordingStorage`, and the concurrency file's existing `async_sessionmaker` wiring. If a test exposes a defect, fix it in the owning task's production file with the smallest change and note it in the handoff.

- [ ] **Step 4: Run the full canonical suite to verify GREEN**

Run with a newly created, never-reused database name:

```bash
set -o pipefail
export P116_RACE_DB=ge_test_p116_m3_races_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_RACE_DB"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_RACE_DB"
uv run pytest services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_apps.py services/api/tests/test_harbor_dataset_reports.py services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_z_harbor_dataset_concurrency.py -q
```

Expected: all selected tests pass; replay is still a no-op, late failure still rolls back the whole publication *and* its attempt row, snapshots are still cleaned up by the importer, lock order is unchanged, and two datasets share one private slug under real contention.

- [ ] **Step 5: Commit the regression proofs**

```bash
git add services/api/tests/test_harbor_dataset_import.py services/api/tests/test_z_harbor_dataset_concurrency.py services/api/tests/harbor_dataset_test_support.py
git commit -m "test(api): re-prove M2 invariants with private apps present"
```

---

### Task 9: Run full local gates, enforce the line cap, and obtain lightweight independent review

**Files:**
- Modify only files already owned by Tasks 1-8 when a check or review identifies a concrete defect.

- [ ] **Step 1: Create a unique full-gate database and run formatting**

```bash
set -o pipefail
export P116_FULL_DB=ge_test_p116_m3_full_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_FULL_DB"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_FULL_DB"
uv run ruff format .
```

Expected: formatter exits 0. Keep the database; do not destructively clean it.

- [ ] **Step 2: Run the complete repository gate**

```bash
set -o pipefail
make check
```

Expected: ruff, formatting, mypy, all non-Docker Python tests, Vitest, and Playwright pass. No ticket-named M3 test may be skipped.

- [ ] **Step 3: Measure the production-line budget separately from tests and migration**

```bash
set -o pipefail
git diff --numstat c437ebc -- services/api/src packages/ge-core/src | awk '$1 ~ /^[0-9]+$/ { added += $1 } END { print "human-authored production additions=" added; if (added > 2500) exit 2; if (added > 2300) exit 1 }'
```

Expected: exit 0 and `human-authored production additions=` at most `2300`. Exit 1 requires reducing the implementation before review; exit 2 is a hard scope failure (M3 ruling 4).

- [ ] **Step 4: Confirm the shared catalog and ticket 113 were not touched**

```bash
set -o pipefail
git diff --name-only c437ebc | tee /tmp/p116-m3-changed-files.txt
git diff --stat c437ebc -- services/api/src/ge_api/db/tables/catalog.py services/api/src/ge_api/routers/authoring.py services/api/src/ge_api/services/app_selection.py services/api/migrations/versions/20260825_0100_116_canonical_dataset_publication.py
```

Expected: the second command prints nothing. Option B's whole claim is that the private aggregate needs no edit to ticket 113's tables, the authoring router, the selector, or M2's own migration; a nonempty diff here means the implementation drifted toward Option A and must be reverted to the planned shape.

- [ ] **Step 5: Run a lightweight independent Devin review against the real diff**

```bash
set -o pipefail
devin -p --permission-mode auto -- "Review only the git diff from c437ebc in this repository for ticket 116 M3. Read the approved design at /Users/djb/Projects/docs-obs/General-Environments/proofs/p1/116-harbor-dataset-import.md (the 'Provenance and private app contract' section and the 'M3 rulings' section at the end) and /Users/djb/Projects/docs-obs/General-Environments/planning/116-m3-private-apps-design.md. Report the exact changed-file count you inspected. Check: private-by-construction schema with no visibility column and no catalog foreign key; no credential value column anywhere; the unknown-vs-catalog-known resolution branch and whether any review state can reach the private path; the completeness gate and whether any field is synthesized; disjointness and task-app-binding triggers; append-only enforcement including TRUNCATE; exactly one durable attempt per terminal report and none for propagating failures or cancellation; M2 invariants preserved (importer-owned cleanup, duplicate short-circuit, lock order, receipt verification, one publication transaction); ticket-113 and M2 files untouched; test causality. Do not edit files. Return blocking findings with file and line, then advisory findings." | tee /tmp/p116-m3-independent-review.txt
```

Expected: reviewer reports a nonzero changed-file count matching `git diff --name-only c437ebc | wc -l` and either `no blocking findings` or concrete file/line findings. A no-op review or wrong file count is invalid and must be rerun.

- [ ] **Step 6: Fix every valid owned finding with strict RED/GREEN evidence**

For each accepted finding: add or strengthen one focused test, run it to observe the described failure, make the smallest production change, and rerun that test. Before the final gate, run `set -o pipefail; export P116_REVIEW_DB=ge_test_p116_m3_review_$(date +%Y%m%d%H%M%S); createdb -h localhost -U ge "$P116_REVIEW_DB"; export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_REVIEW_DB"; make check` so committed concurrency and restart evidence from the prior database cannot affect migration round-trip coverage. Record a one-line reason beside any rebutted finding in the implementation handoff; do not weaken assertions.

- [ ] **Step 7: Commit review fixes and final local evidence**

```bash
git status --short
git add services/api/migrations/versions/20260825_0200_116_private_apps_and_import_attempts.py services/api/src/ge_api/db/tables/dataset_private_apps.py services/api/src/ge_api/db/tables/canonical_datasets.py services/api/src/ge_api/db/tables/__init__.py services/api/src/ge_api/services/harbor_dataset_import.py services/api/src/ge_api/services/harbor_dataset_publish.py services/api/src/ge_api/cli.py services/api/tests/harbor_dataset_test_support.py services/api/tests/test_harbor_dataset_apps.py services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_harbor_dataset_reports.py services/api/tests/test_migrations.py services/api/tests/test_z_harbor_dataset_concurrency.py
git commit -m "test(api): close private app and durable report review findings"
```

Expected: commit succeeds. If review produced no code changes, omit this commit rather than creating an empty commit.

---

### Task 10: Run real GCS, migrated Postgres, and restart-readback acceptance

**Files:**
- No source edits. Use the generated two-app canonical fixture and normal application entry points.

- [ ] **Step 1: Establish non-secret acceptance configuration and a unique evidence database**

```bash
set -o pipefail
export P116_ACCEPT_DB=ge_accept_p116_m3_$(date +%Y%m%d%H%M%S)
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

Expected: ADC check exits 0 without printing the token; Alembic current prints `116b1c2d3e4f (head)`. Do not put credential values in shell history, logs, manifests, Postgres, or evidence files.

- [ ] **Step 2: Generate the two-app fixture and seed only the reviewed prerequisite**

```bash
set -o pipefail
export P116_FIXTURE_ROOT=/tmp/p116-m3-fixture-$P116_ACCEPT_DB
uv run python -c 'import sys; from pathlib import Path; sys.path.insert(0, "services/api/tests"); from harbor_dataset_test_support import write_private_app_fixture; print(write_private_app_fixture(Path("'"$P116_FIXTURE_ROOT"'")).manifest_digest)' > /tmp/p116-m3-manifest-digest.txt
export P116_MANIFEST_DIGEST=$(cat /tmp/p116-m3-manifest-digest.txt)
uv run python -c 'import json, os; from pathlib import Path; manifest = json.loads((Path(os.environ["P116_FIXTURE_ROOT"]) / "harbor-dataset-manifest.v1.json").read_bytes()); print(sorted(app["slug"] for app in manifest["apps"]))'
```

Then seed **only** the approved `secret-app` `CatalogApp` and `RegistryComponent` through normal ORM/session wiring, exactly as M2's acceptance step 2 did, using the generated manifest's `secret-app` entry. Seed nothing at all for `private-app`.

Expected: the fixture digest is `sha256:` plus 64 lowercase hex characters, the manifest declares exactly `['private-app', 'secret-app']`, and the seed transaction exits 0. This setup does not publish a dataset and does not bypass the normal importer.

- [ ] **Step 3: Run the normal admin CLI write and read back both bindings**

```bash
set -o pipefail
uv run ge-ingest dataset "$P116_FIXTURE_ROOT" --expected-digest "$P116_MANIFEST_DIGEST" --as-user dev-admin | tee /tmp/p116-m3-first-import.txt
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "SELECT 'reviewed', app_identity, app_slug, app_version, component_digest, layer_manifest_digest FROM canonical_dataset_components UNION ALL SELECT 'private', app_identity, app_slug, app_version, component_digest, layer_manifest_digest FROM canonical_dataset_private_components ORDER BY 1, 2" > /tmp/p116-m3-bindings.txt
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "SELECT a.app_identity, a.transport, a.command, a.args, a.install_lines, a.is_stateful, a.seed_data_digest, a.state_dump_command, a.state_dump_path, t.name, t.is_destructive, c.env_var, c.required, c.third_party_api FROM dataset_private_apps a LEFT JOIN dataset_private_app_tools t USING (dataset_id, app_identity) LEFT JOIN dataset_private_app_credentials c USING (dataset_id, app_identity) ORDER BY t.name, c.env_var" > /tmp/p116-m3-private-app.txt
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "SELECT count(*) FROM catalog_apps WHERE slug = 'private-app'"
```

Expected: the CLI prints `accepted $P116_MANIFEST_DIGEST apps=2 private=1`; the bindings query shows `secret-app` under `reviewed` and `private-app` under `private` with no overlap; the private-app query shows the exact declared transport, command, args, install lines, stateful flag, seed digest, dump command and path, both tools with their declared `is_destructive` values, and both credential names with no value column in the output; and the catalog count is `0` (116-D1, D2, D4, D5).

- [ ] **Step 4: Materialize the private component from native GCS**

```bash
set -o pipefail
export P116_PRIVATE_TARGET=/tmp/p116-m3-private-$P116_ACCEPT_DB
uv run python - <<'PY'
import asyncio
import os
from pathlib import Path

import sqlalchemy as sa

from ge_api.db.session import session_scope
from ge_api.db.tables import CanonicalDatasetPrivateComponent
from ge_core.adapters.factory import build_object_storage
from ge_core.config import get_settings
from ge_core.hashing import directory_digest


async def verify() -> None:
    storage = build_object_storage(get_settings())
    async with session_scope() as session:
        row = (
            await session.scalars(sa.select(CanonicalDatasetPrivateComponent))
        ).one()
    target = Path(os.environ["P116_PRIVATE_TARGET"])
    assert not target.exists()
    await storage.materialise_dir(row.layer_manifest_digest, target)
    assert directory_digest(target) == row.component_digest
    print(row.app_identity, row.component_digest)


asyncio.run(verify())
PY
```

Expected: the command prints `private-app` and its exact declared tree digest. The target started nonexistent, the bytes came through native `GcsStorage`, and the recomputed directory digest equals the digest the private binding recorded — a private component is content-addressed and materializable exactly like a reviewed one.

- [ ] **Step 5: Prove replay is a no-op and appends a second attempt**

```bash
set -o pipefail
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "SELECT * FROM dataset_private_apps ORDER BY app_identity" > /tmp/p116-m3-private-first.txt
uv run ge-ingest dataset "$P116_FIXTURE_ROOT" --expected-digest "$P116_MANIFEST_DIGEST" --as-user dev-admin | tee /tmp/p116-m3-replay.txt
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "SELECT * FROM dataset_private_apps ORDER BY app_identity" > /tmp/p116-m3-private-replay.txt
cmp /tmp/p116-m3-private-first.txt /tmp/p116-m3-private-replay.txt
```

Expected: replay prints `duplicate $P116_MANIFEST_DIGEST apps=2 private=1` and `cmp` exits 0, proving the private rows and their timestamps are untouched.

- [ ] **Step 6: Read the durable report back from a process that did not write it**

```bash
set -o pipefail
uv run ge-ingest dataset-attempts "$P116_MANIFEST_DIGEST" | tee /tmp/p116-m3-attempts.txt
uv run ge-ingest dataset-attempts "sha256:$(printf '0%.0s' $(seq 64))"; echo "exit=$?"
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "UPDATE import_attempts SET status = 'refused'" ; echo "update exit=$?"
```

Expected: the first command is a **separate process** from every import above and prints two lines — an `accepted` with `private=1` followed by a `duplicate`, both naming the same dataset id (116-C5). The unknown-digest lookup prints the no-attempts message and `exit=1`. The `UPDATE` fails with `import_attempts is append-only` and a nonzero exit, proving the append-only trigger holds against a direct psql write with no application in the path.

- [ ] **Step 7: Record final acceptance and scope evidence**

Record command outputs, the unique database name, the fixture manifest digest, first/replay statuses, both binding projections, the private app's full field projection, the zero catalog-row count, the materialized private component digest, the attempt readback from a fresh process, and the refused `UPDATE`. Record no access token, signed URL, credential value, bucket object body, or sensitive trajectory. State explicitly that the 20-item stratified sample and all 480 APEX tasks were not run in M3, and that the APEX corpus's eleven MCP servers still cannot be proposed as unknown apps until a curator supplies the fields the proof lists as absent.

---

## Final self-review checklist for the implementer

- [ ] Every M3 acceptance row maps to a passing named test or a real acceptance step above: 116-C5, D1, D2, D4 (projection half), D5, and E1.
- [ ] Ticket names are present and passing: `test_unknown_app_auto_registers_private_and_dataset_bound`, `test_unknown_app_cannot_set_shared_visibility`, `test_private_app_records_tools_credentials_state_and_dump_contract`, `test_credential_values_are_never_imported`, `test_conflicting_private_app_identity_is_refused`, alongside M2's `test_known_app_resolves_by_reviewed_component_digest`, which still passes unchanged.
- [ ] `dataset_private_apps` has no review-state, visibility, or catalog foreign key, and `dataset_private_app_credentials` has exactly six columns, none of which can hold a value.
- [ ] A catalog-known slug never reaches the private path in any review state, and the seven M2 reviewed refusal cases still produce their M2 status and code.
- [ ] Nothing is synthesized: every field written to a private row is copied from a field M1 validated, and each completeness-gate check refuses rather than fills in.
- [ ] Every manifest app's identity binds to exactly one of `canonical_dataset_components` or `canonical_dataset_private_components`, proved by both the deferred triggers and a service-level test.
- [ ] Exactly one `import_attempts` row exists per terminal report and none for a propagating storage failure, a post-upload database failure, or cancellation.
- [ ] `import_attempts` refuses `UPDATE`, `DELETE`, and `TRUNCATE`, proved by direct SQL with no application in the path.
- [ ] The durable report survives process restart: a fresh engine reads back the accepted attempt by manifest digest through `ge-ingest dataset-attempts`.
- [ ] M2's invariants are re-proved with a private app present: importer-owned cleanup, duplicate short-circuit before upload, unchanged lock order, receipt verification before any relational write, one publication transaction, and whole-publication rollback on late failure.
- [ ] `catalog.py`, `authoring.py`, `app_selection.py`, and M2's migration are untouched, and `git diff --stat` against them prints nothing.
- [ ] Production additions are at most 2,300 and never exceed 2,500; migration and tests are counted separately.
- [ ] All commands use unique databases and none performs destructive database or GCS cleanup.

## Ratified design points

Both were raised as open questions when this plan was first written and have since been decided by the principal (2026-08-25). They are recorded here so an implementer or reviewer does not reopen them.

1. **An unknown app declaring zero tools is accepted, not refused.** Resources-only MCP servers are legitimate, and M3 ruling 3's destructive-tool review applies to the tools an app declares. `private_app_completeness_gap` has no `tools` branch and `test_incomplete_unknown_app_is_still_unsupported` has no `no_tools` case. V1's closed `AppDefinition` still requires the `tools` key to be present, so an empty list is a declared fact.
2. **No private-app advisory lock is added.** A private app is keyed `(dataset_id, app_identity)` where `dataset_id` is the publication's own primary key, so a private collision requires a dataset-identity collision, which `ge:dataset:` and `identity_conflict` already settle. The existing `ge:component:{identity}` lock covers private identities, and Task 8's two concurrency tests settle the claim empirically rather than by argument.
