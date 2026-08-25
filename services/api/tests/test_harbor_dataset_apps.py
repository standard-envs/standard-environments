"""Ticket 116 M2: approved-component preflight for canonical dataset imports.

Every refusal here happens before a byte reaches CAS and before a row reaches
Postgres. That ordering is the point: an import that uploaded a dataset's
bytes and *then* discovered the app it depends on was never reviewed has
already published the thing review exists to gate.
"""

from __future__ import annotations

import pytest

# The fixtures are re-exported in the redundant-alias form (`x as x`) so a
# test parameter of the same name does not read as a redefinition of the
# import it is meant to resolve against.
from harbor_dataset_test_support import (
    COMPONENT_SLUG,
    PRIVATE_SLUG,
    RecordingStorage,
    canonical_publication_count,
    degrade_private_app,
    insert_reviewed_component,
    private_app_count,
    publisher_for_session,
    read_canonical_projection,
    revise_private_app,
    seed_component_case,
    seed_conflicting_task,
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
from sqlalchemy.ext.asyncio import AsyncSession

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
