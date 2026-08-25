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
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CatalogApp,
    Dataset,
    RegistryComponent,
    Task,
    ValidityGateResult,
)
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState


def test_canonical_dataset_models_name_exact_extension_tables() -> None:
    assert CanonicalDatasetPublication.__tablename__ == "canonical_dataset_publications"
    assert CanonicalDatasetTask.__tablename__ == "canonical_dataset_tasks"
    assert CanonicalDatasetComponent.__tablename__ == "canonical_dataset_components"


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
    session: AsyncSession, admin_user_id: str
) -> CanonicalSqlFixture:
    """Build one complete, valid canonical publication end to end."""
    dataset = Dataset(
        name="fixture/canonical",
        org="fixture",
        version="1",
        content_hash=_digest("dataset-content"),
        task_count=1,
        harbor_payload={},
    )
    session.add(dataset)
    await session.flush()

    task = Task(
        org="fixture",
        name="canonical-task",
        version=1,
        digest=_digest("task-bundle"),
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
        slug="fixture-canonical-app",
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
        digest=_digest("component-tree"),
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
        manifest_digest=_digest("manifest"),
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
            layer_manifest_digest=_digest("layer-manifest"),
        )
    )

    source_task_id = "source-task-0"
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset.dataset_id,
            ordinal=0,
            source_task_id=source_task_id,
            harbor_name="fixture/canonical-task",
            bundle_path="tasks/canonical-task",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest("bundle-manifest"),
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
