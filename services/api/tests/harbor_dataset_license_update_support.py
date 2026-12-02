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

import rfc8785
import sqlalchemy as sa
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import publisher_factory as publisher_factory
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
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
