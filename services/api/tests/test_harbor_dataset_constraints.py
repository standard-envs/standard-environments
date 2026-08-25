"""Ticket 116 M2: raw-SQL integrity for the canonical dataset publication schema.

`insert_valid_canonical_projection` builds one fully valid, end-to-end
projection -- a dataset, a task, a passed gate, an approved app and component,
a publication, a component binding, and complete membership -- and
`apply_invalid_canonical_mutation` breaks exactly one thing about it per named
case. The parametrized test then asserts Postgres, not the ORM, is what
refuses the result.

**Why some mutations are an UPDATE to a row the trigger only reads.** Both
`validate_canonical_dataset_membership()` and
`validate_canonical_component_binding()` are `CONSTRAINT TRIGGER ...
DEFERRABLE INITIALLY DEFERRED`: the check queued by the valid fixture's own
INSERT does not run until `SET CONSTRAINTS ALL IMMEDIATE` (or commit), and
when it finally runs it reads the *current* state of whatever it joins
against -- `datasets.task_count`, `registry_components.review_state`,
`catalog_apps.slug`. So updating one of those referenced rows *after* the
fixture is built, then forcing immediacy, retriggers the original pending
check against the new state. That is a cleaner probe of set-valued integrity
than re-inserting a whole row, and it is why several cases below are a single
`UPDATE` against a table the new schema never even added a trigger to.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetPrivateComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CatalogApp,
    Dataset,
    DatasetPrivateApp,
    DatasetPrivateAppCredential,
    DatasetPrivateAppTool,
    ImportAttempt,
    RegistryComponent,
    Task,
    ValidityGateResult,
)
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState


def test_canonical_dataset_models_name_exact_extension_tables() -> None:
    assert CanonicalDatasetPublication.__tablename__ == "canonical_dataset_publications"
    assert CanonicalDatasetTask.__tablename__ == "canonical_dataset_tasks"
    assert CanonicalDatasetComponent.__tablename__ == "canonical_dataset_components"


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
    # Two referents and no third: the publication that owns the row, and the
    # `users` audit column every table in category B carries. Asserted as an
    # exact set rather than as "not catalog_apps" so that adding *any* new
    # join target -- a shared catalogue, a registry, a promotion pointer --
    # fails here and has to be argued for, which is the whole point of
    # making private-by-default a property of the schema.
    assert {
        constraint.referred_table.name
        for constraint in DatasetPrivateApp.__table__.foreign_key_constraints
    } == {"canonical_dataset_publications", "users"}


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


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


@dataclass(slots=True)
class CanonicalSqlFixture:
    """Identifiers of one fully valid canonical projection, for mutation."""

    dataset_id: UUID
    dataset_name: str
    dataset_version: str
    task_id: UUID
    task_digest: str
    app_id: UUID
    app_slug: str
    app_version: str
    component_id: UUID
    component_digest: str
    source_revision_kind: str
    source_revision_value: str
    source_task_id: str
    created_by: str


async def insert_valid_canonical_projection(
    session: AsyncSession, admin_user_id: str, suffix: str = ""
) -> CanonicalSqlFixture:
    """Build one complete, valid canonical publication end to end.

    *suffix* varies every globally-unique value so a single test may build two
    independent projections. It defaults to empty, which is the exact fixture
    M2's cases were written against.
    """
    dataset = Dataset(
        name=f"fixture/canonical{suffix}",
        org="fixture",
        version="1",
        content_hash=_digest(f"dataset-content{suffix}"),
        task_count=1,
        harbor_payload={},
    )
    session.add(dataset)
    await session.flush()

    task = Task(
        org="fixture",
        name=f"canonical-task{suffix}",
        version=1,
        digest=_digest(f"task-bundle{suffix}"),
        contributor_id=admin_user_id,
        title="Canonical dataset task",
        domain="test",
    )
    session.add(task)
    await session.flush()

    session.add(
        ValidityGateResult(
            task_id=task.task_id,
            digest=task.digest,
            nop_reward=0.0,
            nop_exceptions=0,
            oracle_reward=1.0,
            oracle_exceptions=0,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
            checked_at=datetime.now(UTC),
        )
    )

    app = CatalogApp(
        slug=f"fixture-canonical-app{suffix}",
        name="Fixture Canonical App",
        version="1.0.0",
        source_repo_url="https://example.invalid/fixture-canonical-app.git",
        source_commit="a" * 40,
        license="Apache-2.0",
        transport=McpTransport.STDIO,
        command="/usr/local/bin/fixture-canonical-mcp",
        review_state=SecurityReviewState.APPROVED,
        submitted_by=admin_user_id,
    )
    session.add(app)
    await session.flush()

    # Ticket 113's binding, which the trigger also enforces: the component
    # carries the app's own slug as its name and the app's version as its
    # version. A fixture that drifted from that would be building an
    # app-invalid projection and calling it valid.
    component = RegistryComponent(
        kind=ComponentKind.CATALOG_APP,
        org="fixture",
        name=app.slug,
        version=app.version,
        digest=_digest(f"component-tree{suffix}"),
        publisher_id=admin_user_id,
        app_id=app.app_id,
        review_state=SecurityReviewState.APPROVED,
    )
    session.add(component)
    await session.flush()

    publication = CanonicalDatasetPublication(
        dataset_id=dataset.dataset_id,
        name=dataset.name,
        version=dataset.version,
        source_revision_kind="git_commit",
        source_revision_value="b" * 40,
        manifest_digest=_digest(f"manifest{suffix}"),
        manifest_format="ge.harbor-dataset-manifest/v1",
        converter_name="harbor-import",
        converter_version="1.0.0",
        converter_source_commit="c" * 40,
        converter_mapping_digest=_digest("converter-mapping"),
        harbor_version="1.0.0",
        harbor_source_commit="d" * 40,
        source_upstream="https://example.invalid/source",
        source_digest=_digest("source-tree"),
        license_expression="Apache-2.0",
        license_source="https://example.invalid/license",
        notices=[],
        created_by=admin_user_id,
    )
    session.add(publication)
    await session.flush()

    session.add(
        CanonicalDatasetComponent(
            dataset_id=dataset.dataset_id,
            app_identity="fixture-app-identity",
            app_slug=app.slug,
            app_version=app.version,
            component_id=component.component_id,
            component_digest=component.digest,
            layer_manifest_digest=_digest(f"layer-manifest{suffix}"),
        )
    )

    source_task_id = f"source-task-0{suffix}"
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset.dataset_id,
            ordinal=0,
            source_task_id=source_task_id,
            harbor_name=f"fixture/canonical-task{suffix}",
            bundle_path=f"tasks/canonical-task{suffix}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(f"bundle-manifest{suffix}"),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=0,
            dimensions=[],
            app_identities=["fixture-app-identity"],
        )
    )
    await session.flush()

    return CanonicalSqlFixture(
        dataset_id=dataset.dataset_id,
        dataset_name=dataset.name,
        dataset_version=dataset.version,
        task_id=task.task_id,
        task_digest=task.digest,
        app_id=app.app_id,
        app_slug=app.slug,
        app_version=app.version,
        component_id=component.component_id,
        component_digest=component.digest,
        source_revision_kind=publication.source_revision_kind,
        source_revision_value=publication.source_revision_value,
        source_task_id=source_task_id,
        created_by=admin_user_id,
    )


async def apply_invalid_canonical_mutation(
    session: AsyncSession, fixture: CanonicalSqlFixture, case: str
) -> None:
    """Break exactly one thing about the valid fixture, by raw SQL."""
    if case == "canonical_identity_duplicate":
        # A single WITH-INSERT-SELECT statement: the CTE mints a second legacy
        # `datasets` row sharing the fixture's (name, version) so the second
        # publication's FK to it is satisfiable, and the outer INSERT reuses
        # its returned `dataset_id` to publish under the *same*
        # (name, version, source_revision_kind, source_revision_value) as the
        # fixture's own publication -- tripping `uq_canonical_dataset_identity`
        # (23505) without a second round trip.
        await session.execute(
            sa.text(
                "WITH new_dataset AS ("
                "INSERT INTO datasets "
                "(name, org, version, content_hash, task_count, harbor_payload) "
                "VALUES (:name, 'fixture', :version, :content_hash, 0, '{}'::jsonb) "
                "RETURNING dataset_id"
                ") "
                "INSERT INTO canonical_dataset_publications "
                "(dataset_id, name, version, source_revision_kind, "
                "source_revision_value, "
                "manifest_digest, manifest_format, converter_name, converter_version, "
                "converter_mapping_digest, harbor_version, source_upstream, "
                "license_expression, notices, created_by) "
                "SELECT new_dataset.dataset_id, :name, :version, :kind, :value, "
                ":manifest_digest, 'ge.harbor-dataset-manifest/v1', 'harbor-import', "
                "'1.0.0', :mapping_digest, '1.0.0', 'https://example.invalid/source', "
                "'Apache-2.0', ARRAY[]::text[], :created_by "
                "FROM new_dataset"
            ),
            {
                "name": fixture.dataset_name,
                "version": fixture.dataset_version,
                "content_hash": _digest("duplicate-identity-dataset"),
                "kind": fixture.source_revision_kind,
                "value": fixture.source_revision_value,
                "manifest_digest": _digest("duplicate-identity-manifest"),
                "mapping_digest": _digest("duplicate-identity-mapping"),
                "created_by": fixture.created_by,
            },
        )
    elif case == "manifest_digest_malformed":
        await session.execute(
            sa.text(
                "UPDATE canonical_dataset_publications "
                "SET manifest_digest = 'not-a-digest' "
                "WHERE dataset_id = :dataset_id"
            ),
            {"dataset_id": fixture.dataset_id},
        )
    elif case == "source_revision_kind_open":
        await session.execute(
            sa.text(
                "UPDATE canonical_dataset_publications "
                "SET source_revision_kind = 'branch_tip' "
                "WHERE dataset_id = :dataset_id"
            ),
            {"dataset_id": fixture.dataset_id},
        )
    elif case == "manifest_format_open":
        await session.execute(
            sa.text(
                "UPDATE canonical_dataset_publications "
                "SET manifest_format = 'ge.harbor-dataset-manifest/v2' "
                "WHERE dataset_id = :dataset_id"
            ),
            {"dataset_id": fixture.dataset_id},
        )
    elif case == "legacy_name_version_mismatch":
        await session.execute(
            sa.text(
                "UPDATE canonical_dataset_publications SET name = name || '-mismatch' "
                "WHERE dataset_id = :dataset_id"
            ),
            {"dataset_id": fixture.dataset_id},
        )
    elif case == "membership_gap":
        await session.execute(
            sa.text(
                "UPDATE datasets SET task_count = 2 WHERE dataset_id = :dataset_id"
            ),
            {"dataset_id": fixture.dataset_id},
        )
    elif case == "membership_duplicate_source_task":
        await session.execute(
            sa.text(
                "INSERT INTO canonical_dataset_tasks "
                "(dataset_id, ordinal, source_task_id, harbor_name, bundle_path, "
                "task_id, task_digest, bundle_manifest_digest, step_count, "
                "verifier_environment_mode, environment_type, criterion_count, "
                "dimensions, app_identities) "
                "VALUES (:dataset_id, 1, :source_task_id, "
                "'fixture/canonical-task-duplicate', 'tasks/canonical-task-duplicate', "
                ":task_id, :task_digest, :bundle_manifest_digest, 1, "
                "'separate', 'docker', 0, ARRAY[]::text[], ARRAY[]::text[])"
            ),
            {
                "dataset_id": fixture.dataset_id,
                "source_task_id": fixture.source_task_id,
                "task_id": fixture.task_id,
                "task_digest": fixture.task_digest,
                "bundle_manifest_digest": _digest("duplicate-source-task-bundle"),
            },
        )
    elif case == "task_digest_mismatch":
        await session.execute(
            sa.text(
                "INSERT INTO canonical_dataset_tasks "
                "(dataset_id, ordinal, source_task_id, harbor_name, bundle_path, "
                "task_id, task_digest, bundle_manifest_digest, step_count, "
                "verifier_environment_mode, environment_type, criterion_count, "
                "dimensions, app_identities) "
                "VALUES (:dataset_id, 1, 'source-task-mismatch', "
                "'fixture/canonical-task-mismatch', 'tasks/canonical-task-mismatch', "
                ":task_id, :wrong_digest, :bundle_manifest_digest, 1, "
                "'separate', 'docker', 0, ARRAY[]::text[], ARRAY[]::text[])"
            ),
            {
                "dataset_id": fixture.dataset_id,
                "task_id": fixture.task_id,
                "wrong_digest": _digest("a-digest-that-is-not-the-tasks-digest"),
                "bundle_manifest_digest": _digest("mismatch-source-task-bundle"),
            },
        )
    elif case == "component_digest_mismatch":
        await session.execute(
            sa.text(
                "INSERT INTO canonical_dataset_components "
                "(dataset_id, app_identity, app_slug, app_version, component_id, "
                "component_digest, layer_manifest_digest) "
                "VALUES (:dataset_id, 'fixture-app-identity-mismatch', :app_slug, "
                ":app_version, :component_id, :wrong_digest, :layer_digest)"
            ),
            {
                "dataset_id": fixture.dataset_id,
                "app_slug": fixture.app_slug,
                "app_version": fixture.app_version,
                "component_id": fixture.component_id,
                "wrong_digest": _digest("a-digest-that-is-not-the-components-digest"),
                "layer_digest": _digest("mismatch-layer-manifest"),
            },
        )
    elif case == "component_unapproved":
        await session.execute(
            sa.text(
                "UPDATE registry_components SET review_state = 'submitted' "
                "WHERE component_id = :component_id"
            ),
            {"component_id": fixture.component_id},
        )
    elif case == "component_superseded":
        await session.execute(
            sa.text(
                "UPDATE registry_components "
                "SET superseded_by_component_id = component_id "
                "WHERE component_id = :component_id"
            ),
            {"component_id": fixture.component_id},
        )
    elif case == "component_name_drift":
        await session.execute(
            sa.text(
                "UPDATE registry_components SET name = name || '-drift' "
                "WHERE component_id = :component_id"
            ),
            {"component_id": fixture.component_id},
        )
    elif case == "component_version_drift":
        await session.execute(
            sa.text(
                "UPDATE registry_components SET version = version || '-drift' "
                "WHERE component_id = :component_id"
            ),
            {"component_id": fixture.component_id},
        )
    elif case == "component_wrong_slug":
        await session.execute(
            sa.text(
                "UPDATE catalog_apps SET slug = 'fixture-app-mismatched-slug' "
                "WHERE app_id = :app_id"
            ),
            {"app_id": fixture.app_id},
        )
    else:
        raise AssertionError(case)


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
        "component_name_drift",
        "component_version_drift",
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


async def test_two_unversioned_legacy_datasets_may_not_share_one_content_hash(
    session: AsyncSession,
) -> None:
    """The other half of the uniqueness change: `NULLS NOT DISTINCT`.

    `uq_datasets_name_version_content_hash` widened the legacy key so distinct
    canonical versions may reuse one Harbor suite hash. The permissive half is
    pinned above; this is the half that can silently regress. Drop
    `postgresql_nulls_not_distinct=True` and Postgres's default treatment of
    NULL as distinct from every other NULL lets a second unversioned re-import
    of the same corpus through -- the de-duplication legacy `ingest_dataset`
    relies on, gone with no test failing anywhere.
    """
    first = Dataset(
        name="fixture/unversioned",
        org="fixture",
        version=None,
        content_hash=_digest("unversioned-content"),
        task_count=0,
        harbor_payload={},
    )
    session.add(first)
    await session.flush()

    second = Dataset(
        name=first.name,
        org="fixture",
        version=None,
        content_hash=first.content_hash,
        task_count=0,
        harbor_payload={},
    )
    with pytest.raises(sa.exc.IntegrityError) as caught:
        async with session.begin_nested():
            session.add(second)
            await session.flush()

    assert caught.value.orig.sqlstate == "23505"


@dataclass(slots=True)
class PrivateSqlFixture:
    """One valid canonical projection that also carries a private app.

    Holds the reviewed side too, because several private-app cases are only
    interesting *against* it: the exclusivity trigger needs a reviewed
    component to collide with, and the task-binding trigger needs both halves
    to count as one binding each.
    """

    canonical: CanonicalSqlFixture
    dataset_id: UUID
    app_identity: str
    app_slug: str
    app_version: str
    component_digest: str
    layer_manifest_digest: str
    reviewed_app_identity: str
    attempt_id: UUID
    created_by: str


#: Constant across suffixes on purpose: the coexistence test's whole point is
#: that two datasets may carry *the same* private app, which is only true
#: because the key is `(dataset_id, app_identity)` and nothing global.
PRIVATE_APP_IDENTITY = "fixture-private-identity"
PRIVATE_APP_SLUG = "fixture-private-app"
PRIVATE_APP_VERSION = "2.0.0"


async def insert_valid_private_projection(
    session: AsyncSession, admin_user_id: str, suffix: str = ""
) -> PrivateSqlFixture:
    """Extend a valid canonical projection with a valid private app.

    Builds on `insert_valid_canonical_projection` rather than reimplementing
    the publication, task, and user setup -- an independently-written fixture
    is how "valid" quietly drifts into "valid except for the part this test
    happens not to touch".
    """
    canonical = await insert_valid_canonical_projection(
        session, admin_user_id, suffix=suffix
    )
    component_digest = _digest("private-component-tree")
    layer_manifest_digest = _digest("private-layer-manifest")

    session.add(
        DatasetPrivateApp(
            dataset_id=canonical.dataset_id,
            app_identity=PRIVATE_APP_IDENTITY,
            app_slug=PRIVATE_APP_SLUG,
            app_version=PRIVATE_APP_VERSION,
            component_path=f"components/{PRIVATE_APP_SLUG}",
            component_digest=component_digest,
            layer_manifest_digest=layer_manifest_digest,
            name="Fixture Private App",
            description="An app the manifest declared and we have never reviewed.",
            source_repo_url="https://example.invalid/fixture-private-app.git",
            source_commit="e" * 40,
            license_expression="Apache-2.0",
            transport="stdio",
            command="/usr/local/bin/fixture-private-mcp",
            args=["--serve"],
            url=None,
            image_ref=None,
            install_lines=["pip install fixture-private-mcp"],
            is_stateful=False,
            seed_data_digest=None,
            state_dump_command=None,
            state_dump_path=None,
            created_by=admin_user_id,
        )
    )
    await session.flush()

    # Zero tools would also be valid -- an unknown app that declares none is
    # complete and accepted. One is declared here so the destructive-tool
    # review has something to point at in the mutation cases.
    session.add(
        DatasetPrivateAppTool(
            dataset_id=canonical.dataset_id,
            app_identity=PRIVATE_APP_IDENTITY,
            name="delete_everything",
            description="Declared destructive, never inferred.",
            is_destructive=True,
        )
    )
    session.add(
        DatasetPrivateAppCredential(
            dataset_id=canonical.dataset_id,
            app_identity=PRIVATE_APP_IDENTITY,
            env_var="FIXTURE_PRIVATE_API_KEY",
            description="Named, never valued.",
            required=True,
            third_party_api=True,
        )
    )
    session.add(
        CanonicalDatasetPrivateComponent(
            dataset_id=canonical.dataset_id,
            app_identity=PRIVATE_APP_IDENTITY,
            app_slug=PRIVATE_APP_SLUG,
            app_version=PRIVATE_APP_VERSION,
            component_digest=component_digest,
            layer_manifest_digest=layer_manifest_digest,
        )
    )

    # The task now references both identities, so the private binding is load
    # bearing rather than merely present: drop the private component and the
    # task-binding trigger fires.
    await session.execute(
        sa.text(
            "UPDATE canonical_dataset_tasks "
            "SET app_identities = ARRAY[:reviewed, :private] "
            "WHERE dataset_id = :dataset_id"
        ),
        {
            "reviewed": "fixture-app-identity",
            "private": PRIVATE_APP_IDENTITY,
            "dataset_id": canonical.dataset_id,
        },
    )

    attempt = ImportAttempt(
        manifest_digest=_digest(f"attempt-manifest{suffix}"),
        status="accepted",
        format_version="ge.harbor-dataset-manifest/v1",
        dataset_name=canonical.dataset_name,
        dataset_version=canonical.dataset_version,
        source_revision_kind=canonical.source_revision_kind,
        source_revision_value=canonical.source_revision_value,
        dataset_id=canonical.dataset_id,
        task_total=1,
        app_total=2,
        private_app_total=1,
        diagnostics=[],
        created_by=admin_user_id,
    )
    session.add(attempt)
    await session.flush()

    return PrivateSqlFixture(
        canonical=canonical,
        dataset_id=canonical.dataset_id,
        app_identity=PRIVATE_APP_IDENTITY,
        app_slug=PRIVATE_APP_SLUG,
        app_version=PRIVATE_APP_VERSION,
        component_digest=component_digest,
        layer_manifest_digest=layer_manifest_digest,
        reviewed_app_identity="fixture-app-identity",
        attempt_id=attempt.attempt_id,
        created_by=admin_user_id,
    )


_PRIVATE_APP_UPDATES: dict[str, str] = {
    "private_app_stateful_without_seed": (
        "SET is_stateful = true, state_dump_command = '/usr/local/bin/dump', "
        "state_dump_path = '/var/lib/fixture/state', seed_data_digest = NULL"
    ),
    "private_app_stateful_without_dump": (
        "SET is_stateful = true, seed_data_digest = :seed_digest, "
        "state_dump_command = NULL, state_dump_path = NULL"
    ),
    "private_app_empty_install_lines": "SET install_lines = ARRAY[]::text[]",
    "private_app_bad_source_commit": "SET source_commit = 'not-a-commit'",
    "private_app_http_repo_url": (
        "SET source_repo_url = 'http://example.invalid/fixture-private-app.git'"
    ),
    "private_app_stdio_with_url": (
        "SET url = 'https://example.invalid/fixture-private-mcp'"
    ),
    "private_app_identical_digests": "SET layer_manifest_digest = component_digest",
}

_ATTEMPT_INSERT = (
    "INSERT INTO import_attempts "
    "(manifest_digest, status, dataset_id, task_total, app_total, "
    "private_app_total, diagnostics, created_by) "
    "VALUES (:manifest_digest, :status, :dataset_id, :task_total, :app_total, "
    ":private_app_total, :diagnostics, :created_by)"
)


async def apply_invalid_private_mutation(
    session: AsyncSession, fixture: PrivateSqlFixture, case: str
) -> None:
    """Break exactly one thing about the valid private projection, by raw SQL."""
    if case in _PRIVATE_APP_UPDATES:
        await session.execute(
            sa.text(
                "UPDATE dataset_private_apps "
                f"{_PRIVATE_APP_UPDATES[case]} "
                "WHERE dataset_id = :dataset_id AND app_identity = :app_identity"
            ),
            {
                "dataset_id": fixture.dataset_id,
                "app_identity": fixture.app_identity,
                "seed_digest": _digest("private-seed-data"),
            },
        )
    elif case == "private_component_wrong_digest":
        # Well-formed digest, wrong bytes: the format CHECK is satisfied and
        # only `fk_private_component_exact` can catch it, which is the point
        # of keying the binding on the digest rather than the identity alone.
        await session.execute(
            sa.text(
                "UPDATE canonical_dataset_private_components "
                "SET component_digest = :wrong_digest "
                "WHERE dataset_id = :dataset_id AND app_identity = :app_identity"
            ),
            {
                "dataset_id": fixture.dataset_id,
                "app_identity": fixture.app_identity,
                "wrong_digest": _digest("not-the-private-components-digest"),
            },
        )
    elif case == "private_component_unknown_app":
        await session.execute(
            sa.text(
                "INSERT INTO canonical_dataset_private_components "
                "(dataset_id, app_identity, app_slug, app_version, "
                "component_digest, layer_manifest_digest) "
                "VALUES (:dataset_id, 'ghost-private-identity', 'ghost-private-app', "
                "'1.0.0', :component_digest, :layer_digest)"
            ),
            {
                "dataset_id": fixture.dataset_id,
                "component_digest": fixture.component_digest,
                "layer_digest": fixture.layer_manifest_digest,
            },
        )
    elif case == "binding_in_both_component_tables":
        # One statement, two effects, and the order matters. The INSERT is a
        # *valid* reviewed binding -- it reuses the fixture's approved
        # component, so `validate_canonical_component_binding` is satisfied
        # and only the exclusivity trigger can refuse it. The CTE first drops
        # the private identity from the task's `app_identities`, because
        # otherwise that identity would bind *two* components and the
        # task-binding trigger -- queued by the fixture, so evaluated first --
        # would answer for this case and the exclusivity trigger would never
        # be exercised at all.
        await session.execute(
            sa.text(
                "WITH unreference AS ("
                "UPDATE canonical_dataset_tasks "
                "SET app_identities = ARRAY[:reviewed_identity] "
                "WHERE dataset_id = :dataset_id "
                "RETURNING dataset_id"
                ") "
                "INSERT INTO canonical_dataset_components "
                "(dataset_id, app_identity, app_slug, app_version, component_id, "
                "component_digest, layer_manifest_digest) "
                "SELECT unreference.dataset_id, :app_identity, :app_slug, "
                ":app_version, :component_id, :component_digest, :layer_digest "
                "FROM unreference"
            ),
            {
                "reviewed_identity": fixture.reviewed_app_identity,
                "dataset_id": fixture.dataset_id,
                "app_identity": fixture.app_identity,
                "app_slug": fixture.canonical.app_slug,
                "app_version": fixture.canonical.app_version,
                "component_id": fixture.canonical.component_id,
                "component_digest": fixture.canonical.component_digest,
                "layer_digest": _digest("both-tables-layer-manifest"),
            },
        )
    elif case == "task_app_identity_unbound":
        await session.execute(
            sa.text(
                "UPDATE canonical_dataset_tasks "
                "SET app_identities = app_identities || ARRAY['unbound-identity'] "
                "WHERE dataset_id = :dataset_id"
            ),
            {"dataset_id": fixture.dataset_id},
        )
    elif case == "attempt_status_open":
        await session.execute(
            sa.text(_ATTEMPT_INSERT),
            {
                "manifest_digest": _digest("attempt-open-status"),
                "status": "pending",
                "dataset_id": None,
                "task_total": 0,
                "app_total": 0,
                "private_app_total": 0,
                "diagnostics": "[]",
                "created_by": fixture.created_by,
            },
        )
    elif case == "attempt_dataset_on_refused":
        await session.execute(
            sa.text(_ATTEMPT_INSERT),
            {
                "manifest_digest": _digest("attempt-refused-with-dataset"),
                "status": "refused",
                "dataset_id": fixture.dataset_id,
                "task_total": 0,
                "app_total": 0,
                "private_app_total": 0,
                "diagnostics": "[]",
                "created_by": fixture.created_by,
            },
        )
    elif case == "attempt_private_exceeds_app_total":
        await session.execute(
            sa.text(_ATTEMPT_INSERT),
            {
                "manifest_digest": _digest("attempt-private-exceeds-total"),
                "status": "accepted",
                "dataset_id": None,
                "task_total": 1,
                "app_total": 1,
                "private_app_total": 2,
                "diagnostics": "[]",
                "created_by": fixture.created_by,
            },
        )
    elif case == "attempt_diagnostics_not_array":
        await session.execute(
            sa.text(_ATTEMPT_INSERT),
            {
                "manifest_digest": _digest("attempt-diagnostics-object"),
                "status": "refused",
                "dataset_id": None,
                "task_total": 0,
                "app_total": 0,
                "private_app_total": 0,
                "diagnostics": '{"note": "not an array"}',
                "created_by": fixture.created_by,
            },
        )
    else:
        raise AssertionError(case)


async def test_valid_private_projection_survives_immediate_constraints(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """The fixture the mutation cases mutate is itself accepted.

    Without this, a fixture that quietly stopped being valid would make every
    parametrized case below pass for the wrong reason -- each one would be
    catching the fixture's own breakage rather than its named mutation.
    """
    await insert_valid_private_projection(session, users["admin"])
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))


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


async def test_one_app_identity_may_not_bind_both_component_tables(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """The exclusivity trigger, pinned to its own message.

    The parametrized case only proves *something* refused the row, and the
    neighbouring task-binding trigger answers for a wide class of breakage --
    it did answer for this one until the mutation was narrowed. Asserting the
    message is what keeps the two triggers from covering for each other: drop
    `validate_canonical_app_binding_exclusive` and this fails, where the
    parametrized case would still pass.
    """
    fixture = await insert_valid_private_projection(session, users["admin"])

    with pytest.raises(sa.exc.IntegrityError) as caught:
        async with session.begin_nested():
            await apply_invalid_private_mutation(
                session, fixture, "binding_in_both_component_tables"
            )
            await session.flush()
            await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    assert "exactly one of reviewed or private components" in str(caught.value.orig)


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


async def test_import_attempts_refuse_truncate(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """TRUNCATE does not fire row triggers, so it needs its own.

    Without the statement trigger, "append-only" would have a hole exactly
    the size of the fastest way to empty a table.
    """
    await insert_valid_private_projection(session, users["admin"])

    with pytest.raises(sa.exc.DBAPIError) as caught:
        async with session.begin_nested():
            await session.execute(sa.text("TRUNCATE import_attempts"))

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
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    assert first.dataset_id != second.dataset_id
    assert first.app_slug == second.app_slug


async def test_private_app_with_no_declared_tools_is_complete(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """An unknown app that declares zero tools is accepted (M3 ruling 1).

    There is no minimum-cardinality rule on `dataset_private_app_tools`, and
    this is the test that keeps someone from adding one: deleting every tool
    row must leave a projection Postgres still accepts.
    """
    fixture = await insert_valid_private_projection(session, users["admin"])

    await session.execute(
        sa.text(
            "DELETE FROM dataset_private_app_tools "
            "WHERE dataset_id = :dataset_id AND app_identity = :app_identity"
        ),
        {"dataset_id": fixture.dataset_id, "app_identity": fixture.app_identity},
    )
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    remaining = await session.scalar(
        sa.text(
            "SELECT count(*) FROM dataset_private_app_tools "
            "WHERE dataset_id = :dataset_id"
        ),
        {"dataset_id": fixture.dataset_id},
    )
    assert remaining == 0
