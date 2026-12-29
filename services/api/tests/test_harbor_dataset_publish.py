"""Unit coverage for catalog, identity, receipt, and run admission decisions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Never
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.canonical_datasets import CanonicalDatasetPublication
from ge_api.db.tables.catalog import CatalogApp, RegistryComponent
from ge_api.db.tables.dataset_pipelines import DatasetPipelineRun
from ge_api.db.tables.tasks import Task as TaskRow
from ge_api.services import harbor_dataset_publish as publish_service
from ge_api.services.harbor_dataset_import import (
    AppComponent,
    AppDefinition,
    AppRecord,
    ConversionRecord,
    ConverterRecord,
    DatasetRecord,
    HarborDatasetManifestV1,
    HarborRecord,
    ObjectRecord,
    ProvenanceRecord,
    SourceRevision,
    TaskRecord,
    TaskResources,
    TopologyRecord,
    ValidatedDatasetImport,
    ValidatedObjectSnapshot,
    ValidatedTaskSnapshot,
    ValidationRecord,
    taxonomy_evidence_expectation,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    PrivateAppPlan,
    PublicationPrecheck,
    PublicationRefused,
    ResolvedComponent,
    UploadedDataset,
    _classify_license_diff,
    _classify_locked,
    _first_publication_error,
    _resolve_app_locked,
)
from ge_core.layer_manifest import digest_bytes
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import StoredObject

SEED_DIGEST = f"sha256:{'3' * 64}"
OTHER_DIGEST = f"sha256:{'4' * 64}"
FINISHED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _app_record(
    *, is_stateful: bool = False, seed_data_digest: str | None = None
) -> AppRecord:
    """Build a complete typed app declaration for publication decisions."""
    return AppRecord(
        identity="reviewed-app",
        slug="reviewed-app",
        version="1.0.0",
        component=AppComponent(
            path="components/reviewed-app",
            digest=f"sha256:{'1' * 64}",
            layer_manifest_digest=f"sha256:{'2' * 64}",
            resources=TaskResources(file_count=1, logical_bytes=1, max_file_bytes=1),
            kind="catalog_app",
        ),
        definition=AppDefinition(
            name="Reviewed App",
            description=None,
            source_repo_url="https://example.test/reviewed-app.git",
            source_commit="a" * 40,
            license_expression="MIT",
            transport="stdio",
            command="reviewed-app",
            args=[],
            url=None,
            image_ref=None,
            install_lines=["pip install reviewed-app"],
            tools=[],
            credentials=[],
            is_stateful=is_stateful,
            seed_data_digest=seed_data_digest,
            state_dump_command="dump" if is_stateful else None,
            state_dump_path="/tmp/state.tar" if is_stateful else None,
        ),
    )


def _publication(
    validated: ValidatedDatasetImport,
    *,
    license_expression: str = "UNKNOWN",
    license_source: str | None = None,
) -> CanonicalDatasetPublication:
    """Build the publication row using the manifest's recorded provenance."""
    manifest = validated.manifest
    revision = manifest.dataset.source_revision
    return CanonicalDatasetPublication(
        dataset_id=uuid4(),
        name=manifest.dataset.name,
        version=manifest.dataset.version,
        source_revision_kind=revision.kind,
        source_revision_value=revision.value,
        manifest_digest=validated.manifest_digest,
        manifest_format=manifest.format_version,
        converter_name=manifest.converter.name,
        converter_version=manifest.converter.version,
        converter_source_commit=manifest.converter.source_commit,
        converter_mapping_digest=manifest.converter.mapping_digest,
        harbor_version=manifest.harbor.version,
        harbor_source_commit=manifest.harbor.source_commit,
        source_upstream=manifest.provenance.upstream,
        source_digest=manifest.provenance.source_digest,
        source_published_at=manifest.provenance.source_published_at,
        license_expression=license_expression,
        license_source=license_source,
        notices=list(manifest.provenance.notices),
        created_by=_principal().user_id,
    )


def _principal() -> Principal:
    """Return a typed principal for publisher construction."""
    return Principal(user_id="publisher-test", role=Role.ADMIN, display_name="Test")


def _validated_import(
    *, with_task: bool = True, standalone: tuple[ValidatedObjectSnapshot, ...] = ()
) -> ValidatedDatasetImport:
    """Build a compact real manifest and task snapshot for publisher tests."""
    task = TaskRecord(
        ordinal=0,
        source_task_id="source-task-1",
        harbor_name="fixture/task-1",
        bundle_path="tasks/task-1",
        bundle_digest=f"sha256:{'5' * 64}",
        bundle_manifest_digest=f"sha256:{'6' * 64}",
        resources=TaskResources(file_count=1, logical_bytes=1, max_file_bytes=1),
        conversion=ConversionRecord(status="converted", source_record_digest=None),
        validation=ValidationRecord(
            status="passed",
            validator="fixture-validator",
            validator_version="1.0.0",
            evidence_digest=f"sha256:{'7' * 64}",
        ),
        topology=TopologyRecord(
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=0,
            dimensions=[],
        ),
        app_identities=[],
    )
    manifest = HarborDatasetManifestV1(
        apps=[],
        conversion_failures=[],
        converter=ConverterRecord(
            name="fixture-converter",
            version="1.0.0",
            source_commit=None,
            mapping_digest=f"sha256:{'8' * 64}",
        ),
        dataset=DatasetRecord(
            name="fixture/dataset",
            version="1.0.0",
            title=None,
            description="Publisher test dataset",
            source_revision=SourceRevision(kind="release", value="v1.0.0"),
        ),
        format_version="ge.harbor-dataset-manifest/v1",
        harbor=HarborRecord(version="0.1.0", source_commit=None),
        objects=[item.record for item in standalone],
        provenance=ProvenanceRecord(
            upstream="urn:ge:test:publisher",
            license_expression="UNKNOWN",
            license_source=None,
            source_digest=None,
            notices=[],
        ),
        tasks=[task] if with_task else [],
    )
    manifest_bytes = manifest.model_dump_json().encode()
    return ValidatedDatasetImport(
        manifest=manifest,
        manifest_bytes=manifest_bytes,
        manifest_digest=digest_bytes(manifest_bytes),
        tasks=(ValidatedTaskSnapshot(record=task, snapshot=Path("unused-task")),)
        if with_task
        else (),
        components=(),
        objects=standalone,
    )


def _no_session() -> Never:
    """Fail if a storage or run-guard test tries to open a session."""
    raise AssertionError("publisher opened an unexpected session")


def _catalog_app(record: AppRecord, state: SecurityReviewState) -> CatalogApp:
    """Build the catalog owner from the app's source and runtime declaration."""
    definition = record.definition
    return CatalogApp(
        app_id=uuid4(),
        slug=record.slug,
        name=definition.name,
        version=record.version,
        source_repo_url=definition.source_repo_url,
        source_commit=definition.source_commit,
        license=definition.license_expression,
        transport=McpTransport(definition.transport),
        command=definition.command,
        args=list(definition.args),
        url=definition.url,
        install_lines=list(definition.install_lines),
        is_stateful=definition.is_stateful,
        seed_data_digest=definition.seed_data_digest,
        state_dump_command=definition.state_dump_command,
        state_dump_path=definition.state_dump_path,
        review_state=state,
    )


def _catalog_component(
    record: AppRecord,
    owner: CatalogApp,
    *,
    org: str = "general",
) -> RegistryComponent:
    """Build an approved candidate that matches its manifest and catalog owner."""
    return RegistryComponent(
        component_id=uuid4(),
        app_id=owner.app_id,
        kind=ComponentKind.CATALOG_APP,
        org=org,
        name=record.slug,
        version=record.version,
        digest=record.component.digest,
        publisher_id="reviewer",
        review_state=SecurityReviewState.APPROVED,
        superseded_by_component_id=None,
    )


def _catalog_read(*rows: tuple[RegistryComponent, CatalogApp]) -> AsyncMock:
    """Provide a catalog ownership read and the matching candidate rows."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = True
    session.execute.return_value = Mock(all=Mock(return_value=list(rows)))
    return session


async def test_matching_component_cannot_bind_before_its_catalog_app_is_approved() -> (
    None
):
    """An unreviewed catalog owner cannot be bypassed by a reviewed component."""
    record = _app_record()
    owner = _catalog_app(record, SecurityReviewState.SUBMITTED)
    session = _catalog_read((_catalog_component(record, owner), owner))

    with pytest.raises(PublicationRefused) as refused:
        await _resolve_app_locked(session, record, frozenset())

    assert refused.value.code == "unsupported_app_definition"
    assert refused.value.status == "unsupported"
    assert refused.value.kind == "app"


@pytest.mark.parametrize("invalid", ["unapproved", "superseded", "wrong-kind"])
async def test_owned_slug_refuses_an_ineligible_component(invalid: str) -> None:
    """A catalog-owned slug must bind through an eligible component."""
    record = _app_record()
    owner = _catalog_app(record, SecurityReviewState.APPROVED)
    component = _catalog_component(record, owner)
    if invalid == "unapproved":
        component.review_state = SecurityReviewState.REJECTED
    elif invalid == "superseded":
        component.superseded_by_component_id = uuid4()
    else:
        component.kind = ComponentKind.HARNESS

    with pytest.raises(PublicationRefused) as refused:
        await _resolve_app_locked(
            _catalog_read((component, owner)), record, frozenset()
        )

    assert refused.value.code == "unsupported_app_definition"


async def test_owned_slug_binds_the_active_component_at_the_declared_digest() -> None:
    """Among active candidates the manifest digest selects the binding."""
    record = _app_record()
    owner = _catalog_app(record, SecurityReviewState.APPROVED)
    wrong = _catalog_component(record, owner, org="other")
    wrong.digest = OTHER_DIGEST
    matching = _catalog_component(record, owner)

    binding = await _resolve_app_locked(
        _catalog_read((wrong, owner), (matching, owner)), record, frozenset()
    )

    assert isinstance(binding, ResolvedComponent)
    assert binding.component_id == matching.component_id


async def test_owned_slug_refuses_when_no_active_component_has_the_digest() -> None:
    """An active binding must match the digest that the manifest declares."""
    record = _app_record()
    owner = _catalog_app(record, SecurityReviewState.APPROVED)
    component = _catalog_component(record, owner)
    component.digest = OTHER_DIGEST

    with pytest.raises(PublicationRefused) as refused:
        await _resolve_app_locked(
            _catalog_read((component, owner)), record, frozenset()
        )

    assert refused.value.code == "reviewed_component_conflict"
    assert refused.value.kind == "app"


async def test_owned_slug_refuses_ambiguous_matching_components() -> None:
    """Equal digests in two active rows do not authorize an arbitrary binding."""
    record = _app_record()
    owner = _catalog_app(record, SecurityReviewState.APPROVED)
    first = _catalog_component(record, owner)
    second = _catalog_component(record, owner, org="other")

    with pytest.raises(PublicationRefused) as refused:
        await _resolve_app_locked(
            _catalog_read((first, owner), (second, owner)), record, frozenset()
        )

    assert refused.value.code == "reviewed_component_conflict"


@pytest.mark.parametrize(
    ("seed_data_digest", "declared_digests", "expected_detail"),
    [
        pytest.param(None, frozenset(), "seed_data_digest", id="missing-seed"),
        pytest.param(
            SEED_DIGEST, frozenset(), "seed_data_digest_undeclared", id="undeclared"
        ),
        pytest.param(SEED_DIGEST, frozenset({SEED_DIGEST}), None, id="declared-seed"),
    ],
)
async def test_private_stateful_app_requires_its_seed_to_be_declared(
    seed_data_digest: str | None,
    declared_digests: frozenset[str],
    expected_detail: str | None,
) -> None:
    """Only a declared seed lets a stateful private app enter the plan."""
    record = _app_record(is_stateful=True, seed_data_digest=seed_data_digest)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = False

    if expected_detail is not None:
        with pytest.raises(PublicationRefused) as refused:
            await _resolve_app_locked(session, record, declared_digests)
        assert refused.value.code == "unsupported_app_definition"
        assert (
            refused.value.detail
            == f"incomplete private app definition: {expected_detail}"
        )
    else:
        binding = await _resolve_app_locked(session, record, declared_digests)
        assert isinstance(binding, PrivateAppPlan)


async def test_same_manifest_identity_short_circuits_to_the_published_duplicate() -> (
    None
):
    """An exact replay resolves to the existing publication and its app count."""
    validated = _validated_import()
    publication = _publication(validated)
    session = AsyncMock(spec=AsyncSession)
    session.scalar = AsyncMock(side_effect=[publication, 2])
    storage = AsyncMock()
    storage.get_prefix.return_value = b"not a manifest"

    result = await _classify_locked(session, validated, storage)

    assert result.duplicate is True
    assert result.dataset_id == publication.dataset_id
    assert result.published_private_app_total == 2


async def test_legacy_suite_identity_collision_refuses_before_task_classification() -> (
    None
):
    """A legacy suite row already owning this task set blocks a second identity."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar = AsyncMock(side_effect=[None, uuid4()])
    session.execute.return_value = []

    with pytest.raises(PublicationRefused) as refused:
        await _classify_locked(session, _validated_import(), AsyncMock())

    assert refused.value.code == "identity_conflict"
    assert refused.value.kind == "dataset"


async def test_task_identity_with_different_archive_is_refused() -> None:
    """An indexed task digest cannot be rebound to a different archive digest."""
    validated = _validated_import()
    task = validated.tasks[0].record
    org, name = task.harbor_name.split("/", maxsplit=1)
    session = AsyncMock(spec=AsyncSession)
    session.scalar = AsyncMock(side_effect=[None, None])
    session.execute.return_value = [
        TaskRow(
            org=org,
            name=name,
            digest=task.bundle_digest,
            archive_digest=OTHER_DIGEST,
        )
    ]

    with pytest.raises(PublicationRefused) as refused:
        await _classify_locked(session, validated, AsyncMock())

    assert refused.value.code == "task_identity_conflict"
    assert refused.value.kind == "task"


@pytest.mark.parametrize(
    (
        "stored_license",
        "incoming_license",
        "incoming_license_source",
        "change_description",
        "resolved_published_at",
        "expected",
    ),
    [
        pytest.param(
            "UNKNOWN",
            "MIT",
            "https://example.test/license",
            False,
            False,
            "backfill",
            id="unknown-backfill",
        ),
        pytest.param(
            "MIT",
            "MIT",
            "https://example.test/license",
            False,
            False,
            "duplicate",
            id="same-license",
        ),
        pytest.param(
            "Apache-2.0",
            "MIT",
            "https://example.test/license",
            False,
            False,
            "conflict",
            id="known-conflict",
        ),
        pytest.param(
            "MIT", "UNKNOWN", None, False, False, "conflict", id="known-to-unknown"
        ),
        pytest.param(
            "MIT",
            "MIT",
            "https://example.test/other-license",
            False,
            False,
            "conflict",
            id="license-source-conflict",
        ),
        pytest.param(
            "UNKNOWN",
            "MIT",
            "https://example.test/license",
            True,
            False,
            "conflict",
            id="content-drift",
        ),
        pytest.param(
            "UNKNOWN",
            "MIT",
            "https://example.test/license",
            False,
            True,
            "backfill",
            id="resolved-published-date",
        ),
    ],
)
async def test_license_change_is_allowed_only_as_a_metadata_backfill(
    stored_license: str,
    incoming_license: str,
    incoming_license_source: str | None,
    change_description: bool,
    resolved_published_at: bool,
    expected: str,
) -> None:
    """Only a license-only change on identical manifest content is accepted."""
    validated = _validated_import()
    stored = validated.manifest
    provenance = stored.provenance.model_copy(
        update={
            "license_expression": incoming_license,
            "license_source": incoming_license_source,
            "source_published_at": FINISHED_AT if resolved_published_at else None,
        }
    )
    incoming = stored.model_copy(update={"provenance": provenance})
    if change_description:
        incoming = incoming.model_copy(
            update={
                "dataset": stored.dataset.model_copy(
                    update={"description": "different dataset contents"}
                )
            }
        )
    publication = _publication(
        validated,
        license_expression=stored_license,
        license_source=(
            None if stored_license == "UNKNOWN" else "https://example.test/license"
        ),
    )
    if resolved_published_at:
        publication.source_published_at = FINISHED_AT
    storage = AsyncMock()
    storage.get_prefix.return_value = stored.model_dump_json().encode()

    outcome = await _classify_license_diff(storage, publication, incoming)

    assert outcome == expected


async def test_license_diff_accepts_added_date_provenance_on_already_dated_row() -> (
    None
):
    """Adding provenance to a dated stored manifest stays a license backfill."""
    validated = _validated_import()
    stored = validated.manifest.model_copy(
        update={
            "provenance": validated.manifest.provenance.model_copy(
                update={"source_published_at": FINISHED_AT}
            )
        }
    )
    incoming = stored.model_copy(
        update={
            "provenance": stored.provenance.model_copy(
                update={
                    "license_expression": "MIT",
                    "license_source": "https://example.test/license",
                    "source_published_at_source": "https://github.com/example/repo",
                    "source_published_at_kind": "upstream_repo_created",
                }
            )
        }
    )
    publication = _publication(
        validated, license_expression="UNKNOWN", license_source=None
    )
    publication.source_published_at = FINISHED_AT
    storage = AsyncMock()
    storage.get_prefix.return_value = stored.model_dump_json().encode()

    outcome = await _classify_license_diff(storage, publication, incoming)

    assert outcome == "backfill"


@pytest.mark.parametrize(
    ("stored_bytes", "max_manifest_bytes"),
    [
        pytest.param(b"not-json", 64, id="malformed"),
        pytest.param(None, 8, id="oversized-valid-json"),
    ],
)
async def test_license_comparison_refuses_unreadable_stored_manifests(
    stored_bytes: bytes | None,
    max_manifest_bytes: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed or oversized prior manifest cannot authorize a backfill."""
    validated = _validated_import()
    if stored_bytes is None:
        stored_bytes = validated.manifest.model_dump_json().encode()
    monkeypatch.setattr(publish_service, "MAX_LAYER_MANIFEST_BYTES", max_manifest_bytes)
    storage = AsyncMock()
    storage.get_prefix.return_value = stored_bytes

    outcome = await _classify_license_diff(
        storage,
        _publication(validated),
        validated.manifest,
    )

    assert outcome == "conflict"


@pytest.mark.parametrize(
    "wrong_receipt",
    [pytest.param("digest", id="digest"), pytest.param("size", id="size")],
)
async def test_upload_refuses_a_manifest_receipt_that_disagrees_with_the_import(
    wrong_receipt: str,
) -> None:
    """A manifest upload must return both the declared digest and byte count."""
    validated = _validated_import(with_task=False)
    receipt_digest = (
        OTHER_DIGEST if wrong_receipt == "digest" else validated.manifest_digest
    )
    receipt_size = len(validated.manifest_bytes) + (1 if wrong_receipt == "size" else 0)
    storage = AsyncMock()
    storage.put_bytes.return_value = StoredObject(
        digest=receipt_digest,
        size_bytes=receipt_size,
        content_type="application/vnd.ge.harbor-dataset-manifest.v1+json",
    )
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=storage,
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )

    with pytest.raises(PublicationRefused) as refused:
        await publisher.upload(
            validated,
            PublicationPrecheck(duplicate=False, components=()),
        )

    assert refused.value.code == "publication_conflict"
    assert refused.value.kind == "storage"


async def test_upload_unwraps_a_wrong_standalone_object_receipt() -> None:
    """A bad standalone receipt leaves the upload group as a publication refusal."""
    record = ObjectRecord(
        digest=digest_bytes(b"x"),
        kind="blob",
        content_type="application/octet-stream",
        size_bytes=1,
    )
    validated = _validated_import(
        with_task=False,
        standalone=(ValidatedObjectSnapshot(record, Path("unused-object")),),
    )
    storage = AsyncMock()
    storage.put_bytes.return_value = StoredObject(
        digest=validated.manifest_digest,
        size_bytes=len(validated.manifest_bytes),
        content_type=publish_service.MANIFEST_CONTENT_TYPE,
    )
    storage.upload_concurrency = 4
    storage.put_file.return_value = StoredObject(
        digest=OTHER_DIGEST,
        size_bytes=record.size_bytes,
        content_type=record.content_type,
    )
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=storage,
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )

    with pytest.raises(PublicationRefused) as refused:
        await publisher.upload(
            validated,
            PublicationPrecheck(duplicate=False, components=()),
        )

    assert refused.value.code == "publication_conflict"
    assert refused.value.kind == "storage"


def test_publication_refusal_wins_over_other_upload_group_errors() -> None:
    """A domain refusal takes priority over transient sibling errors."""
    refusal = PublicationRefused("publication_conflict", kind="storage")
    group = BaseExceptionGroup(
        "publication upload",
        [
            OSError("upload failed"),
            BaseExceptionGroup("nested", [asyncio.CancelledError(), refusal]),
        ],
    )

    assert _first_publication_error(group) is refusal


def test_first_non_cancellation_error_wins_without_a_publication_refusal() -> None:
    """Without a domain refusal, error priority preserves the first root cause."""
    first = TimeoutError("storage timed out")
    second = OSError("another sibling failed")
    group = BaseExceptionGroup(
        "publication upload", [asyncio.CancelledError(), first, second]
    )

    assert _first_publication_error(group) is first


@pytest.mark.parametrize(
    ("finished_at", "missing", "should_refuse"),
    [
        pytest.param(None, True, True, id="missing-run"),
        pytest.param(FINISHED_AT, False, True, id="finished-run"),
        pytest.param(None, False, False, id="unfinished-run"),
    ],
)
async def test_only_a_missing_or_finished_run_blocks_publication(
    finished_at: datetime | None, missing: bool, should_refuse: bool
) -> None:
    """The publication run guard refuses terminal and absent run rows."""
    run_id = uuid4()
    run = (
        None if missing else DatasetPipelineRun(run_id=run_id, finished_at=finished_at)
    )
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = Mock(one_or_none=Mock(return_value=run))
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=_no_session,
        allow_legacy_unclassified=True,
        run_id=run_id,
    )

    if should_refuse:
        with pytest.raises(PublicationRefused) as refused:
            await publisher._check_run_unfinished(session)
        assert refused.value.code == "publication_run_finished"
        assert refused.value.kind == "run"
    else:
        await publisher._check_run_unfinished(session)


def test_taxonomy_evidence_expectation_is_the_same_for_every_dataset_version(
    tmp_path: Path,
) -> None:
    """A republished task keeps its evidence digest, so its taxonomy row is reused."""
    (tmp_path / "instruction.md").write_text("Resolve the assigned incident.")
    (tmp_path / "task.toml").write_text('[environment]\nsubtype = "browser"\n')
    validated = _validated_import()
    task = validated.manifest.tasks[0]
    first = validated.manifest.dataset
    republished = first.model_copy(update={"version": "1.0.1"})

    assert taxonomy_evidence_expectation(
        task, tmp_path, republished
    ) == taxonomy_evidence_expectation(task, tmp_path, first)


async def test_publish_locked_inherits_earliest_sibling_source_published_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dateless new version inherits the earliest sibling's date and provenance."""
    validated = _validated_import(with_task=False)
    assert validated.manifest.provenance.source_published_at is None
    sibling_date = datetime(2025, 4, 22, 1, 10, 50, tzinfo=UTC)
    sibling_source = "https://github.com/example/bench"
    sibling_kind = "upstream_repo_created"
    added: list[object] = []

    sibling_result = Mock()
    sibling_result.one_or_none = Mock(
        return_value=(sibling_date, sibling_source, sibling_kind)
    )
    session = AsyncMock(spec=AsyncSession)
    session.add = Mock(side_effect=added.append)
    session.execute = AsyncMock(return_value=sibling_result)

    monkeypatch.setattr(
        "ge_api.services.publication_ranking.publication_families_for_name",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.returned_fork_families",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_canonical_members",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_canonical_task_counts",
        AsyncMock(),
    )
    monkeypatch.setattr("ge_api.services.lock_order.lock_families", AsyncMock())
    monkeypatch.setattr(
        publish_service, "index_prepared_bundles", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(publish_service, "mark_dataset_round_registry", Mock())
    monkeypatch.setattr(publish_service, "project_then_mark", AsyncMock())
    monkeypatch.setattr(publish_service, "refresh_listings", AsyncMock())
    monkeypatch.setattr(publish_service, "_mark_publication_current", AsyncMock())

    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )
    uploaded = publish_service.UploadedDataset(components=(), tasks=(), objects=())

    await publisher._publish_locked(
        session,
        validated,
        uploaded,
        PublicationPrecheck(duplicate=False, components=()),
    )

    publications = [
        row for row in added if isinstance(row, CanonicalDatasetPublication)
    ]
    assert len(publications) == 1
    assert publications[0].source_published_at == sibling_date
    assert publications[0].source_published_at_source == sibling_source
    assert publications[0].source_published_at_kind == sibling_kind
    sibling_queries = [
        call.args[0].compile()
        for call in session.execute.await_args_list
        if call.args
        and "canonical_dataset_publications.source_published_at IS NOT NULL"
        in str(call.args[0].compile())
    ]
    assert len(sibling_queries) == 1
    query_sql = str(sibling_queries[0])
    assert "canonical_dataset_publications.name =" in query_sql
    assert (
        "ORDER BY canonical_dataset_publications.source_published_at ASC" in query_sql
    )
    assert list(sibling_queries[0].params.values()) == [
        validated.manifest.dataset.name,
        1,
    ]


async def test_publish_locked_keeps_manifest_source_published_at_without_sibling_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit manifest date and provenance skip the sibling lookup."""
    base = _validated_import(with_task=False)
    manifest_date = datetime(2026, 6, 5, tzinfo=UTC)
    manifest_source = "https://github.com/example/bench/releases/tag/v1.0.0"
    manifest = base.manifest.model_copy(
        update={
            "provenance": base.manifest.provenance.model_copy(
                update={
                    "source_published_at": manifest_date,
                    "source_published_at_source": manifest_source,
                    "source_published_at_kind": "upstream_release",
                }
            )
        }
    )
    validated = ValidatedDatasetImport(
        manifest=manifest,
        manifest_bytes=manifest.model_dump_json().encode(),
        manifest_digest=base.manifest_digest,
        components=base.components,
        tasks=base.tasks,
        objects=base.objects,
    )
    added: list[object] = []

    session = AsyncMock(spec=AsyncSession)
    session.add = Mock(side_effect=added.append)
    session.execute = AsyncMock()

    monkeypatch.setattr(
        "ge_api.services.publication_ranking.publication_families_for_name",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.returned_fork_families",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.lock_canonical_members",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_canonical_task_counts",
        AsyncMock(),
    )
    monkeypatch.setattr("ge_api.services.lock_order.lock_families", AsyncMock())
    monkeypatch.setattr(
        publish_service, "index_prepared_bundles", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(publish_service, "mark_dataset_round_registry", Mock())
    monkeypatch.setattr(publish_service, "project_then_mark", AsyncMock())
    monkeypatch.setattr(publish_service, "refresh_listings", AsyncMock())
    monkeypatch.setattr(publish_service, "_mark_publication_current", AsyncMock())

    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )
    uploaded = publish_service.UploadedDataset(components=(), tasks=(), objects=())

    await publisher._publish_locked(
        session,
        validated,
        uploaded,
        PublicationPrecheck(duplicate=False, components=()),
    )

    publications = [
        row for row in added if isinstance(row, CanonicalDatasetPublication)
    ]
    assert len(publications) == 1
    assert publications[0].source_published_at == manifest_date
    assert publications[0].source_published_at_source == manifest_source
    assert publications[0].source_published_at_kind == "upstream_release"
    sibling_queries = [
        call.args[0].compile()
        for call in session.execute.await_args_list
        if call.args
        and "canonical_dataset_publications.source_published_at IS NOT NULL"
        in str(call.args[0].compile())
    ]
    assert sibling_queries == []


async def test_publish_bounds_standalone_workers_and_orders_receipts() -> None:
    """The 2,000-object TestPrism case needs only four workers at concurrency four."""
    objects = tuple(
        ValidatedObjectSnapshot(
            ObjectRecord(
                digest=digest_bytes(i.to_bytes(2)),
                kind="blob",
                content_type="application/octet-stream",
                size_bytes=2,
            ),
            Path(str(i)),
        )
        for i in range(2000)
    )
    validated = _validated_import(with_task=False, standalone=objects)
    workers = set()
    active = peak = 0

    async def put_file(
        source: Path, *, expected_digest: str, content_type: str
    ) -> StoredObject:
        """Yield so every worker can start before the first receipt arrives."""
        nonlocal active, peak
        workers.add(asyncio.current_task())
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return StoredObject(
            digest=expected_digest, size_bytes=2, content_type=content_type
        )

    storage = Mock(upload_concurrency=4, put_file=put_file)
    storage.put_bytes = AsyncMock(
        return_value=StoredObject(
            digest=validated.manifest_digest,
            size_bytes=len(validated.manifest_bytes),
            content_type=publish_service.MANIFEST_CONTENT_TYPE,
        )
    )
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=storage,
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )
    uploaded = await publisher.upload(
        validated, PublicationPrecheck(duplicate=False, components=())
    )
    assert peak == 4
    assert len(workers) == 4
    assert [item.digest for item in uploaded.objects] == sorted(
        item.record.digest for item in objects
    )


async def test_pipeline_upload_alerts_once_per_stall_and_rearms_after_progress(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A live upload can stop advancing twice without an activity restart."""
    from ge_core.publish_progress import end_pass, file_done

    run_id = uuid4()
    validated = _validated_import()
    session = AsyncMock(spec=AsyncSession)
    scope = Mock()
    scope.return_value = AsyncMock()
    scope.return_value.__aenter__.return_value = session
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=scope,
        run_id=run_id,
        allow_legacy_unclassified=True,
    )
    monkeypatch.setattr(
        publisher,
        "precheck",
        AsyncMock(return_value=PublicationPrecheck(duplicate=False, components=())),
    )
    loop = asyncio.get_running_loop()
    deadlines: list[tuple[Callable[[], None], Mock]] = []
    schedule = loop.call_later

    def capture(delay, callback, *args, **kwargs):
        """Hold the one-minute deadline and leave other timers alone."""
        if delay == 60:
            handle = Mock()
            deadlines.append((callback, handle))
            return handle
        return schedule(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", capture)

    async def stalled(*args):
        """Drive the upload through two stalls and an interrupted attempt."""
        assert len(deadlines) == 1
        deadlines[0][0]()
        deadlines[0][0]()
        await asyncio.sleep(0)
        assert session.execute.await_count == 2
        file_done()
        await asyncio.sleep(0)
        assert len(deadlines) == 2
        deadlines[1][0]()
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    monkeypatch.setattr(publisher, "upload", stalled)
    try:
        with pytest.raises(asyncio.CancelledError):
            await publisher.publish(validated)
    finally:
        end_pass()
    assert deadlines[-1][1].cancel.called
    from ge_api.services import dataset_upload_alerts as alerts

    caplog.set_level("INFO", logger=alerts.__name__)
    calls = session.execute.await_args_list
    assert all("upload_stall" in str(call.args[0]) for call in calls[::2])
    for call in calls[1::2]:
        params = list(call.args[0].compile().params.values())
        channel, payload = params
        assert channel == alerts.CHANNEL
        alerts.receive(None, 0, channel, payload)
    delivered = [
        alerts.UploadNotice.model_validate_json(
            list(call.args[0].compile().params.values())[1]
        ).state
        for call in calls[1::2]
    ]
    assert delivered == ["stalled", "recovered", "stalled", "stopped"]
    lines = [
        r
        for r in caplog.records
        if r.name == alerts.__name__ and r.levelname == "CRITICAL"
    ]
    assert len(lines) == 2
    assert all(
        str(run_id) in r.message and validated.manifest_digest in r.message
        for r in lines
    )
    assert "files=0/" in lines[0].message
    assert "files=1/" in lines[1].message


async def test_upload_progress_and_cancellation_disarm_deadlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Progress on a filesystem thread and scope exit cancel the old deadlines."""
    from ge_api.services import dataset_upload_alerts as alerts

    loop = asyncio.get_running_loop()
    schedule = loop.call_later
    timers = []

    def capture(delay, callback, *args, **kwargs):
        """Retain the scheduled handles for each successive receipt."""
        timer = schedule(delay, callback, *args, **kwargs)
        if delay == 60:
            timers.append(timer)
        return timer

    monkeypatch.setattr(loop, "call_later", capture)
    scope = Mock()
    with pytest.raises(asyncio.CancelledError):
        async with alerts.watch_upload(uuid4(), OTHER_DIGEST, 20, scope) as progress:
            assert progress is not None
            for count in range(1, 10):
                await asyncio.to_thread(progress, count)
                progress(count)
            raise asyncio.CancelledError
    assert len(timers) == 10
    assert all(timer.cancelled() for timer in timers)
    scope.assert_not_called()


async def test_upload_alert_delivery_failure_preserves_publication_outcome(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unavailable notification connection cannot fail the transfer."""
    from ge_api.services import dataset_upload_alerts as alerts

    monkeypatch.setattr(alerts, "STALL_SECONDS", 0)
    scope = Mock(side_effect=OSError("connection lost"))
    async with alerts.watch_upload(uuid4(), OTHER_DIGEST, 1, scope):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert "Dataset upload notice failed" in caplog.text
    assert scope.call_count == 2


async def test_registered_publisher_declares_before_transfer_and_keeps_partial_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted upload leaves a receipt without opening publication."""
    from contextlib import contextmanager

    from ge_core.ports.storage import InventoryStorage

    record = ObjectRecord(
        digest=digest_bytes(b"ok"), size_bytes=2, kind="blob", content_type=None
    )
    validated = _validated_import(
        with_task=False, standalone=(ValidatedObjectSnapshot(record, Path("source")),)
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = validated.manifest_digest
    scope = Mock(return_value=AsyncMock())
    scope.return_value.__aenter__.return_value = session
    storage = Mock(spec=InventoryStorage, generation_namespace="bucket")

    @contextmanager
    def observe(callback):
        """Keep the real publisher and its transaction boundaries."""
        storage.receipt = callback
        yield

    storage.upload_receipts = observe
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=storage,
        session_scope=scope,
        run_id=uuid4(),
        allow_legacy_unclassified=True,
    )
    monkeypatch.setattr(
        publisher,
        "precheck",
        AsyncMock(return_value=PublicationPrecheck(duplicate=False, components=())),
    )

    async def transfer(*args):
        """Lose the connection immediately after the first receipt."""
        assert session.execute.await_args.args[1][0]["digest"] == record.digest
        await storage.receipt(record.digest, 2)
        raise TimeoutError

    monkeypatch.setattr(publisher, "upload", transfer)
    with pytest.raises(TimeoutError):
        await publisher.publish(validated)
    calls = [str(c.args[0]) for c in session.execute.await_args_list]
    assert "UPDATE dataset_upload_objects" in calls[2]
    assert "UPDATE dataset_pipeline_runs" in calls[4]


async def test_non_inventory_upload_error_does_not_write_a_terminal_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inventory receipt checks cannot change legacy storage error handling."""
    from ge_core.storage_stream import CorruptObject

    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=Mock(),
        allow_legacy_unclassified=True,
    )
    record = AsyncMock()
    monkeypatch.setattr(publisher, "record_terminal", record)
    monkeypatch.setattr(
        publisher,
        "precheck",
        AsyncMock(return_value=PublicationPrecheck(duplicate=False, components=())),
    )
    monkeypatch.setattr(
        publisher, "upload", AsyncMock(side_effect=CorruptObject("legacy upload"))
    )
    with pytest.raises(CorruptObject, match="legacy upload"):
        await publisher.publish(_validated_import())
    record.assert_not_awaited()


@pytest.mark.parametrize("linked", [True, False])
async def test_publication_fence_links_only_matching_live_run(linked: bool) -> None:
    """A cancellation or competing publication that wins the row prevents commit."""
    from sqlalchemy.dialects import postgresql

    run_id, dataset_id = uuid4(), uuid4()
    validated = _validated_import()
    scope = Mock(return_value=AsyncMock())
    session = AsyncMock(spec=AsyncSession)
    scope.return_value.__aenter__.return_value = session
    session.sync_session = Mock(info={})
    session.sync_session.in_nested_transaction.return_value = False
    session.execute.return_value = Mock(
        one_or_none=Mock(return_value=DatasetPipelineRun(run_id=run_id))
    )
    session.scalar.return_value = run_id if linked else None
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=scope,
        run_id=run_id,
        allow_legacy_unclassified=True,
    )
    await publisher.record_terminal(
        publisher._report(validated, "duplicate"), dataset_id
    )
    (fence,) = session.sync_session.info.values()
    session.scalar.assert_not_awaited()
    if linked:
        await fence(session)
    else:
        with pytest.raises(PublicationRefused):
            await fence(session)
    query = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = str(query)
    assert "UPDATE dataset_pipeline_runs" in sql
    assert "publication_dataset_id IS NULL" in sql
    assert "finished_at IS NULL" in sql
    assert {run_id, dataset_id, validated.manifest_digest} <= set(query.params.values())
    assert list(query.params.values()).count(dataset_id) == 2


@pytest.mark.parametrize("failure", ["missing", "bad_receipt", "corrupt"])
async def test_registered_gate_precedes_canonical_writes(monkeypatch, failure) -> None:
    """A deleted object defers the run and a false receipt refuses publication."""
    from dataclasses import replace

    from ge_api.services.dataset_transfers import DeferredUploads
    from ge_core.ports.storage import InventoryStorage

    record = ObjectRecord(
        digest=digest_bytes(b"ok"), size_bytes=2, kind="blob", content_type=None
    )
    validated = replace(
        _validated_import(
            with_task=False,
            standalone=(ValidatedObjectSnapshot(record, Path("source")),),
        ),
        source=Mock(),
        objects=(),
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = validated.manifest_digest
    session.execute.return_value = [(record.digest, 2, "blob")]
    scope = Mock(return_value=AsyncMock())
    scope.return_value.__aenter__.return_value = session
    storage = Mock(spec=InventoryStorage, generation_namespace="bucket")
    storage.available_generations.return_value = {}
    if failure == "corrupt":
        from ge_core.storage_stream import CorruptObject

        storage.available_generations.side_effect = CorruptObject(
            f"private-path {record.digest}"
        )
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=storage,
        session_scope=scope,
        run_id=uuid4(),
        allow_legacy_unclassified=True,
    )
    monkeypatch.setattr(
        publisher,
        "precheck",
        AsyncMock(return_value=PublicationPrecheck(duplicate=False, components=())),
    )
    receipt = StoredObject(
        digest=record.digest, size_bytes=3 if failure == "bad_receipt" else 2
    )
    monkeypatch.setattr(
        publisher, "upload", AsyncMock(return_value=UploadedDataset((), (), (receipt,)))
    )
    terminal = AsyncMock()
    monkeypatch.setattr(publisher, "record_terminal", terminal)
    if failure != "missing":
        await publisher.publish(validated)
        diagnostic = terminal.await_args.args[0].diagnostics[0]
        assert diagnostic.code == "publication_conflict"
        assert record.digest in diagnostic.detail
        assert "private-path" not in diagnostic.detail
    else:
        with pytest.raises(DeferredUploads) as pending:
            await publisher.publish(validated)
        assert set(pending.value.digests) == {record.digest, validated.manifest_digest}
        terminal.assert_not_awaited()
    assert all(
        "lock_timeout" not in str(call.args[0])
        for call in session.execute.await_args_list
    )
    session.add.assert_not_called()


@pytest.mark.parametrize("outcome", ["new", "racing_duplicate", "license", "cancel"])
async def test_final_classification_commits_receipt_and_link_together(
    outcome: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation at the commit hook aborts an otherwise successful transaction."""
    from contextlib import asynccontextmanager

    run_id, dataset_id = uuid4(), uuid4()
    validated = _validated_import(with_task=False)
    storage = AsyncMock()
    storage.put_bytes.return_value = StoredObject(
        digest=validated.manifest_digest, size_bytes=len(validated.manifest_bytes)
    )
    committed = []
    rolled_back = []

    @asynccontextmanager
    async def scope():
        """Simulate the last before-commit hook and publish only surviving writes."""
        session = AsyncMock(spec=AsyncSession)
        session.sync_session = Mock(info={})
        session.sync_session.in_nested_transaction.return_value = False
        session.execute.return_value = Mock(
            one_or_none=Mock(return_value=DatasetPipelineRun(run_id=run_id))
        )
        pending = []
        session.add.side_effect = pending.append

        async def commit():
            """Track any early commit as well as the normal scope exit."""
            committed.extend(pending)
            pending.clear()

        session.commit.side_effect = commit
        yield session
        receipt = pending[-1]
        if session.sync_session.info:
            assert receipt.dataset_id == dataset_id
            (fence,) = session.sync_session.info.values()
            session.scalar.return_value = run_id if outcome != "cancel" else None
            if outcome == "cancel":
                session.execute.return_value.one_or_none.return_value = None
            try:
                await fence(session)
            except PublicationRefused:
                rolled_back.extend(pending)
                raise
        else:
            assert receipt.status == "refused"
        await session.commit()

    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=storage,
        session_scope=scope,
        run_id=run_id,
        allow_legacy_unclassified=True,
    )
    license_only = outcome == "license"
    initial = PublicationPrecheck(
        duplicate=False,
        components=(),
        metadata_updated=license_only,
        dataset_id=dataset_id if license_only else None,
    )
    final = PublicationPrecheck(
        duplicate=outcome == "racing_duplicate",
        components=(),
        metadata_updated=license_only,
        dataset_id=dataset_id,
    )
    monkeypatch.setattr(publisher, "precheck", AsyncMock(return_value=initial))
    monkeypatch.setattr(
        publish_service, "_classify_locked", AsyncMock(return_value=final)
    )
    publication = _publication(validated)
    publication.dataset_id = dataset_id

    async def stage_publication(session, *args):
        """Put a canonical row in the same pending transaction as the receipt."""
        session.add(publication)
        return dataset_id

    create = AsyncMock(side_effect=stage_publication)
    update = AsyncMock(return_value=dataset_id)
    monkeypatch.setattr(publisher, "_publish_locked", create)
    monkeypatch.setattr(publisher, "_update_license_locked", update)
    report = await publisher.publish(validated)
    assert committed[-1].status == report.status
    assert committed[:-1] == ([publication] if outcome == "new" else [])
    if outcome == "cancel":
        assert len(committed) == 1 and committed[0].status == "refused"
        assert rolled_back[0] is publication
        assert rolled_back[1].status == "accepted"
    else:
        assert not rolled_back
    assert report.status == {"cancel": "refused", "racing_duplicate": "duplicate"}.get(
        outcome, "accepted"
    )
    assert create.await_count == int(outcome in {"new", "cancel"})
    assert update.await_count == int(license_only)
    storage.put_bytes.assert_awaited_once()


@pytest.mark.parametrize("license_only", [False, True])
@pytest.mark.parametrize("case", ["complete", "repair", "still_missing", "corrupt"])
async def test_registered_shortcut_checks_live_dependencies(
    monkeypatch: pytest.MonkeyPatch, license_only: bool, case: str
) -> None:
    """An existing publication can lose a dependency between two imports."""
    from dataclasses import replace

    from ge_api.services.dataset_transfers import DeferredUploads
    from ge_core.ports.storage import InventoryStorage
    from ge_core.storage_stream import CorruptObject

    record = ObjectRecord(
        digest=digest_bytes(b"ok"), size_bytes=2, kind="blob", content_type=None
    )
    validated = replace(
        _validated_import(
            with_task=False,
            standalone=(ValidatedObjectSnapshot(record, Path("source")),),
        ),
        source=Mock(),
        objects=(),
    )
    storage = Mock(spec=InventoryStorage, generation_namespace="bucket")
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=storage,
        session_scope=_no_session,
        run_id=uuid4(),
        allow_legacy_unclassified=True,
    )
    pre = PublicationPrecheck(
        duplicate=not license_only,
        components=(),
        dataset_id=uuid4(),
        metadata_updated=license_only,
    )
    monkeypatch.setattr(publisher, "precheck", AsyncMock(return_value=pre))
    terminal, update, send = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(publisher, "record_terminal", terminal)
    monkeypatch.setattr(publisher, "_publish_license_update", update)
    monkeypatch.setattr(publisher, "_transfer_inventory", send)
    missing = {record.digest}
    if license_only:
        missing.add(validated.manifest_digest)
    outcomes = {
        "complete": [set()],
        "repair": [missing, set()],
        "still_missing": [missing, missing],
        "corrupt": [CorruptObject(f"wrong size for {record.digest}")],
    }
    check = AsyncMock(side_effect=outcomes[case])
    monkeypatch.setattr(publish_service.UploadInventory, "declare", AsyncMock())
    monkeypatch.setattr(publish_service.UploadInventory, "outstanding", check)
    if case == "still_missing":
        with pytest.raises(DeferredUploads):
            await publisher.publish(validated)
        terminal.assert_not_awaited()
        update.assert_not_awaited()
    else:
        await publisher.publish(validated)
        if case == "corrupt":
            assert terminal.await_args.args[0].status == "refused"
            update.assert_not_awaited()
        elif license_only:
            update.assert_awaited_once()
        else:
            assert terminal.await_args.args[0].status == "duplicate"
    if case in ("repair", "still_missing"):
        send.assert_awaited_once_with(validated, only=missing)
    else:
        send.assert_not_awaited()
    assert check.await_count == len(outcomes[case])


async def test_reconnect_recovers_active_stall(monkeypatch) -> None:
    """Replay only the notices that still describe a running upload."""
    from ge_api.services import dataset_upload_alerts as alerts

    scope = Mock(return_value=AsyncMock())
    session = scope.return_value.__aenter__.return_value
    session.scalars.return_value = ["active"]
    receive = Mock()
    monkeypatch.setattr(alerts, "receive", receive)
    await alerts.resync(scope)
    receive.assert_called_once_with(None, 0, alerts.CHANNEL, "active")
    query = session.scalars.await_args.args[0]
    assert {"running", "publish"} <= set(query.compile().params.values())
    assert "finished_at IS NULL" in str(query)
    assert "upload_stall IS NOT NULL" in str(query)


async def test_publish_locked_keeps_missing_org_detail_on_task_org_refusal(
    monkeypatch,
) -> None:
    """An admin publishing a dataset into a missing task org gets the org reason."""
    from ge_api.services.bundles import TaskOrgRefused

    validated = _validated_import(with_task=False)
    session = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.publication_families_for_name",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.returned_fork_families",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.publication_trial_families",
        AsyncMock(return_value=(set(), set())),
    )
    detail = (
        "Org 'acme' does not exist. Create it under Settings, Task orgs, "
        "or leave the org out to publish under your own."
    )
    monkeypatch.setattr(
        publish_service,
        "index_prepared_bundles",
        AsyncMock(side_effect=TaskOrgRefused(detail)),
    )
    publisher = PostgresDatasetPublisher(
        principal=_principal(),
        storage=AsyncMock(),
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )
    uploaded = publish_service.UploadedDataset(components=(), tasks=(), objects=())

    with pytest.raises(PublicationRefused) as refused:
        await publisher._publish_locked(
            session,
            validated,
            uploaded,
            PublicationPrecheck(duplicate=False, components=()),
        )

    assert refused.value.code == "task_identity_conflict"
    assert refused.value.kind == "task"
    assert refused.value.detail == detail
