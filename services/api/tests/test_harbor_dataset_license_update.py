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
from pathlib import Path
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


async def test_dateless_publication_accepts_the_same_revision_with_a_date(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """A rerun that now resolves the upstream date is a duplicate, not a conflict."""
    publisher = publisher_factory(valid_storage())
    dateless = _revise_manifest(
        canonical_import, provenance_update={"source_published_at": None}
    )
    first = await publisher.publish(dateless)
    assert first.status == "accepted"
    held = datetime(2026, 2, 12, tzinfo=UTC)
    row = await _published_row(session, first.dataset_identity)
    row.source_published_at = held
    await session.commit()

    dated = _revise_manifest(
        canonical_import,
        provenance_update={"source_published_at": datetime(2026, 2, 13, tzinfo=UTC)},
    )
    second = await publisher.publish(dated)

    assert second.status == "duplicate"
    assert second.dataset_identity == first.dataset_identity
    assert await canonical_publication_count(session) == 1
    row = await _published_row(session, second.dataset_identity)
    assert row.manifest_digest == dateless.manifest_digest
    assert row.source_published_at == held


async def test_dated_publication_refuses_a_different_date(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """A stored date is never overridden: a rerun carrying another one is refused."""
    publisher = publisher_factory(valid_storage())
    stored = _revise_manifest(
        canonical_import,
        provenance_update={"source_published_at": datetime(2026, 2, 12, tzinfo=UTC)},
    )
    first = await publisher.publish(stored)
    assert first.status == "accepted"

    other = _revise_manifest(
        canonical_import,
        provenance_update={"source_published_at": datetime(2026, 2, 13, tzinfo=UTC)},
    )
    second = await publisher.publish(other)

    assert second.status == "refused"
    assert [item.code for item in second.diagnostics] == ["identity_conflict"]
    row = await _published_row(session, first.dataset_identity)
    assert row.manifest_digest == stored.manifest_digest


async def test_dateless_row_refuses_a_dated_rerun(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """A row still without a date would lose the new one, so the rerun is refused."""
    publisher = publisher_factory(valid_storage())
    dateless = _revise_manifest(
        canonical_import, provenance_update={"source_published_at": None}
    )
    first = await publisher.publish(dateless)
    assert first.status == "accepted"

    dated = _revise_manifest(
        canonical_import,
        provenance_update={"source_published_at": datetime(2026, 2, 13, tzinfo=UTC)},
    )
    second = await publisher.publish(dated)

    assert second.status == "refused"
    assert [item.code for item in second.diagnostics] == ["identity_conflict"]
    row = await _published_row(session, first.dataset_identity)
    assert row.source_published_at is None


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


async def _verify_stage(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    envelopes: Path,
    *,
    manifest_digest: str,
    publication_dataset_id: UUID | None,
    task_total: int,
) -> dict[str, object]:
    """Run the pipeline's verify activity for one run row over the test session;
    its run lock goes under `envelopes`."""
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_envelope_root=envelopes)  # type: ignore[arg-type]
    )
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


async def test_verify_finds_the_publication_a_license_only_update_kept(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The row keeps its first manifest digest, so the run's own digest misses it;
    the dataset id the publish stage recorded on the run names it instead."""
    publisher = publisher_factory(valid_storage())
    await publisher.publish(canonical_import)
    relicensed = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:ticket134:license",
        },
    )
    updated = await publisher.publish(relicensed)
    assert [item.code for item in updated.diagnostics] == ["license_metadata_updated"]
    row = await _published_row(session, updated.dataset_identity)
    assert row.manifest_digest != relicensed.manifest_digest

    recorded = await _verify_stage(
        session,
        monkeypatch,
        tmp_path,
        manifest_digest=relicensed.manifest_digest,
        publication_dataset_id=row.dataset_id,
        task_total=len(relicensed.manifest.tasks),
    )

    assert recorded == {"at_stage": "verify", "stage": "verify"}


async def test_verify_still_finds_a_normal_publication_by_its_manifest_digest(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A first publish is found by digest alone, before the run names a dataset."""
    publisher = publisher_factory(valid_storage())
    first = await publisher.publish(canonical_import)
    assert first.status == "accepted"

    recorded = await _verify_stage(
        session,
        monkeypatch,
        tmp_path,
        manifest_digest=canonical_import.manifest_digest,
        publication_dataset_id=None,
        task_total=len(canonical_import.manifest.tasks),
    )

    assert recorded == {"at_stage": "verify", "stage": "verify"}


@pytest.mark.parametrize("names_a_dataset", [False, True])
async def test_verify_refuses_a_run_whose_publication_never_landed(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    names_a_dataset: bool,
) -> None:
    """Neither the digest nor a dataset id that names no row counts as published."""
    publisher = publisher_factory(valid_storage())
    await publisher.publish(canonical_import)

    with pytest.raises(ApplicationError) as caught:
        await _verify_stage(
            session,
            monkeypatch,
            tmp_path,
            manifest_digest="sha256:" + "0" * 64,
            publication_dataset_id=uuid4() if names_a_dataset else None,
            task_total=len(canonical_import.manifest.tasks),
        )

    assert caught.value.type == "publication_missing"


async def test_verify_checks_the_task_count_of_a_license_only_update(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Finding the row by dataset id does not skip the membership count check."""
    publisher = publisher_factory(valid_storage())
    await publisher.publish(canonical_import)
    relicensed = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:test:ticket134:license",
        },
    )
    updated = await publisher.publish(relicensed)
    row = await _published_row(session, updated.dataset_identity)

    with pytest.raises(ApplicationError) as caught:
        await _verify_stage(
            session,
            monkeypatch,
            tmp_path,
            manifest_digest=relicensed.manifest_digest,
            publication_dataset_id=row.dataset_id,
            task_total=len(relicensed.manifest.tasks) + 1,
        )

    assert caught.value.type == "publication_count_mismatch"
