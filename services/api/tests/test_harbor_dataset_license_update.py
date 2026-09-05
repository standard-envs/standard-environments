"""Ticket 134 P1-b: re-curating a published dataset with a newly-found license.

Every fixture manifest here starts life with `license_expression: "UNKNOWN"`
(the on-disk fixture, `data/harbor-dataset-v1`). `_revise_manifest` produces a
second, real `HarborDatasetManifestV1` from the one M1 already validated --
canonically re-serialised the same way `harbor_dataset_curate.write_manifest`
does -- so a license-only edit is genuinely byte-identical to the original
everywhere else, and a dataset-field edit is genuinely not.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
import rfc8785
import sqlalchemy as sa
from harbor_dataset_test_support import (
    PublisherFactory,
    canonical_publication_count,
    valid_storage,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import publisher_factory as publisher_factory
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import PublicationPrecheck
from ge_core.layer_manifest import digest_bytes


def _revise_manifest(
    validated: ValidatedDatasetImport,
    *,
    provenance_update: dict[str, Any] | None = None,
    dataset_update: dict[str, Any] | None = None,
) -> ValidatedDatasetImport:
    manifest = validated.manifest
    if provenance_update:
        manifest = manifest.model_copy(
            update={
                "provenance": manifest.provenance.model_copy(update=provenance_update)
            }
        )
    if dataset_update:
        manifest = manifest.model_copy(
            update={"dataset": manifest.dataset.model_copy(update=dataset_update)}
        )
    document = manifest.model_dump(mode="json")
    if manifest.provenance.source_published_at is None:
        document["provenance"].pop("source_published_at")
    raw = rfc8785.dumps(document) + b"\n"
    return dataclasses.replace(
        validated,
        manifest=manifest,
        manifest_bytes=raw,
        manifest_digest=digest_bytes(raw),
    )


async def _published_row(
    session: AsyncSession, dataset_identity: tuple[str, str, str, str]
) -> CanonicalDatasetPublication:
    """The one publication a report's four-part identity resolves to."""
    name, version, kind, value = dataset_identity
    row = await session.scalar(
        sa.select(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.name == name,
            CanonicalDatasetPublication.version == version,
            CanonicalDatasetPublication.source_revision_kind == kind,
            CanonicalDatasetPublication.source_revision_value == value,
        )
    )
    assert row is not None
    return row


async def test_license_only_change_is_accepted_and_persisted(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    storage = valid_storage()
    publisher = publisher_factory(storage)

    first = await publisher.publish(canonical_import)
    assert first.status == "accepted"

    relicensed = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:ticket134:license",
        },
    )
    second = await publisher.publish(relicensed)

    assert second.status == "accepted"
    assert second.dataset_identity == first.dataset_identity
    assert [item.code for item in second.diagnostics] == ["license_metadata_updated"]
    assert await canonical_publication_count(session) == 1

    row = await _published_row(session, second.dataset_identity)
    assert row.license_expression == "MIT"
    assert row.license_source == "urn:ge:test:ticket134:license"
    # manifest_digest stays the admitted record: run_groups.py folds it into
    # cohort identity (task_set_digest, BenchmarkIdentity.dataset_digest).
    assert row.manifest_digest == canonical_import.manifest_digest


async def test_known_to_known_license_resubmission_is_still_refused(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """The supersession is an UNKNOWN backfill only, never a relicensing (P2)."""
    storage = valid_storage()
    publisher = publisher_factory(storage)

    first = await publisher.publish(canonical_import)
    assert first.status == "accepted"

    mit = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:ticket134:license",
        },
    )
    accepted = await publisher.publish(mit)
    assert accepted.status == "accepted"

    gpl = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "GPL-3.0",
            "license_source": "urn:ge:test:ticket134:license-resubmission",
        },
    )
    second = await publisher.publish(gpl)

    assert second.status == "refused"
    assert [item.code for item in second.diagnostics] == ["identity_conflict"]
    row = await _published_row(session, first.dataset_identity)
    assert row.license_expression == "MIT"
    assert row.manifest_digest == canonical_import.manifest_digest


async def test_change_touching_dataset_fields_is_still_refused(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    storage = valid_storage()
    publisher = publisher_factory(storage)

    first = await publisher.publish(canonical_import)
    assert first.status == "accepted"

    revised = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:ticket134:license",
        },
        dataset_update={"description": "A materially different description."},
    )
    second = await publisher.publish(revised)

    assert second.status == "refused"
    assert [item.code for item in second.diagnostics] == ["identity_conflict"]
    assert await canonical_publication_count(session) == 1
    row = await _published_row(session, first.dataset_identity)
    assert row.license_expression == "UNKNOWN"
    assert row.manifest_digest == canonical_import.manifest_digest


async def test_late_classified_backfill_updates_in_place_not_a_second_row(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Precheck sees nothing, but the final lock finds an UNKNOWN publication
    another transaction just landed -- still an in-place update (ticket 134)."""
    storage = valid_storage()
    publisher = publisher_factory(storage)

    first = await publisher.publish(canonical_import)
    assert first.status == "accepted"

    async def fake_precheck(_validated: ValidatedDatasetImport) -> PublicationPrecheck:
        return PublicationPrecheck(duplicate=False, components=())

    monkeypatch.setattr(publisher, "precheck", fake_precheck)

    mit = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:ticket134:license",
        },
    )
    second = await publisher.publish(mit)

    assert second.status == "accepted"
    assert second.dataset_identity == first.dataset_identity
    assert [item.code for item in second.diagnostics] == ["license_metadata_updated"]
    assert await canonical_publication_count(session) == 1
    row = await _published_row(session, first.dataset_identity)
    assert row.license_expression == "MIT"
    assert row.manifest_digest == canonical_import.manifest_digest


async def test_metadata_update_is_idempotent(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    storage = valid_storage()
    publisher = publisher_factory(storage)

    await publisher.publish(canonical_import)
    relicensed = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:ticket134:license",
        },
    )
    first_update = await publisher.publish(relicensed)
    assert first_update.status == "accepted"

    second_update = await publisher.publish(relicensed)

    assert second_update.status == "duplicate"
    assert second_update.dataset_identity == first_update.dataset_identity
    assert await canonical_publication_count(session) == 1
    row = await _published_row(session, first_update.dataset_identity)
    assert row.license_expression == "MIT"
    assert row.manifest_digest == canonical_import.manifest_digest
