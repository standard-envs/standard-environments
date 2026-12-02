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
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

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
from temporalio.exceptions import ApplicationError

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import PublicationPrecheck
from ge_core.layer_manifest import digest_bytes
from ge_orchestrator.dataset_activities import DatasetActivities
from ge_orchestrator.dataset_workflow import DatasetWorkflowInput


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


















async def _verify_stage(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    manifest_digest: str,
    publication_dataset_id: UUID | None,
    task_total: int,
) -> dict[str, object]:
    """Run the pipeline's verify activity for one run row over the test session."""
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]
    run = SimpleNamespace(
        manifest_digest=manifest_digest,
        publication_dataset_id=publication_dataset_id,
        task_total=task_total,
    )
    recorded: dict[str, object] = {}

    async def load_context(request: DatasetWorkflowInput) -> SimpleNamespace:
        """The run row verify reads, without a pipeline registry behind it."""
        del request
        return SimpleNamespace(run=run)

    async def record_update(run_id: str, **values: object) -> None:
        """Keep what verify would have written to the run row."""
        del run_id
        recorded.update(values)

    @asynccontextmanager
    async def test_session_scope(settings: object) -> AsyncIterator[AsyncSession]:
        """Hand verify the suite's own rolled-back session."""
        del settings
        yield session

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", test_session_scope
    )
    await activities.verify(
        DatasetWorkflowInput(run_id="run", definition_id="definition", definition={})
    )
    return recorded








