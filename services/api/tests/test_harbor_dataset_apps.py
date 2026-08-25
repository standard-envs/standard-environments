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
    RecordingStorage,
    canonical_publication_count,
    insert_reviewed_component,
    publisher_for_session,
    seed_component_case,
    seed_conflicting_task,
    valid_storage,
)
from harbor_dataset_test_support import canonical_app_fixture as canonical_app_fixture
from harbor_dataset_test_support import canonical_app_import as canonical_app_import
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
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
        ("unknown", "unsupported", "unsupported_app_definition"),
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
