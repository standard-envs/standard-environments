"""Ticket 116 M2: approved-component preflight for canonical dataset imports.

Every refusal here happens before a byte reaches CAS and before a row reaches
Postgres. That ordering is the point: an import that uploaded a dataset's
bytes and *then* discovered the app it depends on was never reviewed has
already published the thing review exists to gate.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

# The fixtures are re-exported in the redundant-alias form (`x as x`) so a
# test parameter of the same name does not read as a redefinition of the
# import it is meant to resolve against.
from harbor_dataset_test_support import (
    COMPONENT_SLUG,
    CREDENTIAL_CANARIES,
    PRIVATE_SLUG,
    PRIVATE_VERSION,
    RecordingStorage,
    canonical_publication_count,
    dataset_id_for,
    degrade_private_app,
    insert_reviewed_binding_for,
    insert_reviewed_component,
    insert_unrelated_publication,
    private_app_count,
    publisher_for_session,
    read_canonical_projection,
    read_private_projection,
    revise_private_app,
    scan_publication_text_for,
    seed_component_case,
    seed_conflicting_task,
    shared_catalog_row_counts,
    valid_storage,
)
from harbor_dataset_test_support import canonical_app_fixture as canonical_app_fixture
from harbor_dataset_test_support import canonical_app_import as canonical_app_import
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import (
    canonical_private_app_fixture as canonical_private_app_fixture,
)
from harbor_dataset_test_support import (
    canonical_private_app_import as canonical_private_app_import,
)
from harbor_dataset_test_support import (
    renamed_private_app_fixture as renamed_private_app_fixture,
)
from harbor_dataset_test_support import (
    renamed_private_app_import as renamed_private_app_import,
)
from harbor_dataset_test_support import (
    reviewed_private_fixture_catalog as reviewed_private_fixture_catalog,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CatalogApp, DatasetPrivateAppCredential
from ge_api.db.tables import Task as TaskRow
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import PublicationRefused
from ge_core.models.catalog import SecurityReviewState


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
        ("app_unapproved", "unsupported", "unsupported_app_definition"),
        ("component_unapproved", "unsupported", "unsupported_app_definition"),
        ("superseded", "unsupported", "unsupported_app_definition"),
        ("ambiguous", "refused", "reviewed_component_conflict"),
        ("digest_mismatch", "refused", "reviewed_component_conflict"),
        ("name_mismatch", "unsupported", "unsupported_app_definition"),
        ("version_mismatch", "unsupported", "unsupported_app_definition"),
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


async def test_existing_task_archive_conflict_refuses_before_upload(
    session: AsyncSession,
    users: dict[str, str],
    canonical_import: ValidatedDatasetImport,
) -> None:
    await seed_conflicting_task(
        session, users["admin"], canonical_import, "bundle_manifest_digest"
    )
    storage = RecordingStorage(valid_storage())
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    with pytest.raises(PublicationRefused) as caught:
        await publisher.precheck(canonical_import)

    assert caught.value.code == "task_identity_conflict"
    assert storage.calls == []


async def test_existing_task_name_with_new_digest_creates_a_new_version(
    session: AsyncSession,
    users: dict[str, str],
    canonical_import: ValidatedDatasetImport,
) -> None:
    """A corrected benchmark release preserves the old task and adds version 2."""
    await seed_conflicting_task(
        session, users["admin"], canonical_import, "bundle_digest"
    )
    publisher = publisher_for_session(session, users["admin"], storage=valid_storage())

    report = await publisher.publish(canonical_import)

    assert report.status == "accepted"
    task = canonical_import.tasks[0].record
    org, _, name = task.harbor_name.partition("/")
    rows = list(
        await session.scalars(
            sa.select(TaskRow)
            .where(TaskRow.org == org, TaskRow.name == name)
            .order_by(TaskRow.version)
        )
    )
    assert [row.version for row in rows] == [1, 2]
    assert rows[1].digest == task.bundle_digest
    assert rows[1].archive_digest == task.bundle_manifest_digest


async def test_publication_binds_every_app_to_its_reviewed_component(
    session: AsyncSession,
    users: dict[str, str],
    canonical_app_import: ValidatedDatasetImport,
) -> None:
    """The app half of the publication transaction, checked by the trigger.

    `_publish_locked` forces `SET CONSTRAINTS ALL IMMEDIATE`, so
    `validate_canonical_component_binding()` has already run against these rows
    by the time `publish` returns -- an accepted report is itself the assertion
    that Postgres agreed the binding was to an approved, non-superseded
    catalog component of an approved app.
    """
    approved = await insert_reviewed_component(
        session,
        users["admin"],
        canonical_app_import.components[0].record,
        app_state=SecurityReviewState.APPROVED,
        component_state=SecurityReviewState.APPROVED,
    )
    storage = valid_storage()
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    report = await publisher.publish(canonical_app_import)

    assert report.status == "accepted"
    assert report.app_total == 1
    projection = await read_canonical_projection(
        session, report.dataset_identity, storage
    )
    record = canonical_app_import.components[0].record
    assert [item.app_identity for item in projection.components] == [record.identity]
    binding = projection.components[0]
    assert binding.component_id == approved.component_id
    assert binding.component_digest == approved.digest
    assert binding.app_slug == record.slug
    assert binding.app_version == record.version
    assert binding.layer_manifest_digest == record.component.layer_manifest_digest
    assert [item.app_identities for item in projection.tasks] == [[record.identity]]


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
    assert await private_app_count(session) == 0


async def test_unknown_app_with_no_declared_tools_still_plans_privately(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
) -> None:
    """Zero declared tools is a stated fact, not a missing field.

    A resources-only MCP server declares none, and the destructive-tool review
    applies to the tools an app declares. Task 1 pinned this in Postgres by
    giving the tool table no minimum cardinality; this is the other half,
    because the completeness gate is where a `if not tools` would be added
    first and where it would be hardest to see.
    """
    reviewed_record = next(
        item.record
        for item in canonical_private_app_import.components
        if item.record.slug == COMPONENT_SLUG
    )
    await insert_reviewed_component(
        session,
        users["admin"],
        reviewed_record,
        app_state=SecurityReviewState.APPROVED,
        component_state=SecurityReviewState.APPROVED,
    )
    toolless = revise_private_app(canonical_private_app_import, tools=[])
    publisher = publisher_for_session(session, users["admin"])

    precheck = await publisher.precheck(toolless)

    assert [item.record.identity for item in precheck.private_apps] == [PRIVATE_SLUG]
    assert precheck.private_apps[0].record.definition.tools == []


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
        app_version="1.0.0",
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


async def test_the_credential_sweep_reaches_the_rows_it_claims_to_cover(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """The canary scan's own claim, checked against a string that is there.

    Without this, `test_credential_values_are_never_imported` would pass just
    as happily against a sweep that read no rows at all -- an empty result is
    the same answer whether nothing leaked or nothing was looked at. Searching
    for values the publication genuinely wrote proves the sweep reaches the
    private aggregate, and that a real leak would have a name to report.

    The JSON column is checked separately from the text ones because it is a
    different mechanism: `harbor_payload` is where a value would sit nested
    inside a document rather than in a column of its own, which is exactly
    the hiding place a column-typed reader would walk straight past.
    """
    definition = next(
        item.record.definition
        for item in canonical_private_app_import.components
        if item.record.slug == PRIVATE_SLUG
    )
    publisher = publisher_for_session(session, users["admin"])

    report = await publisher.publish(canonical_private_app_import)

    assert report.status == "accepted"
    assert "dataset_private_apps.name" in await scan_publication_text_for(
        session, (definition.name,)
    )
    assert "dataset_private_app_credentials.env_var" in (
        await scan_publication_text_for(
            session, tuple(item.env_var for item in definition.credentials)
        )
    )
    assert "datasets.harbor_payload" in await scan_publication_text_for(
        session, (canonical_private_app_import.manifest.dataset.name,)
    )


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
