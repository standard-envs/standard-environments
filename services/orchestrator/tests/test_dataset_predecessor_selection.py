"""Predecessor selection and its durable run decision."""

from uuid import uuid4

import pytest

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.services.harbor_dataset_import import HarborDatasetManifestV1

MAPPING = "sha256:" + "a" * 64


def manifest(version: str, *, revision: str = "revision") -> HarborDatasetManifestV1:
    """A canonical task-only manifest for the selection fixtures."""
    return HarborDatasetManifestV1.model_validate(
        {
            "dataset": {
                "name": "example/dataset",
                "description": "Example task dataset.",
                "version": version,
                "source_revision": {"kind": "opaque", "value": revision},
            },
            "converter": {
                "name": "converter",
                "version": "1",
                "source_commit": None,
                "mapping_digest": MAPPING,
            },
            "harbor": {"version": "1", "source_commit": None},
            "provenance": {
                "upstream": "urn:dataset:example",
                "license_expression": "UNKNOWN",
                "license_source": None,
                "source_digest": None,
                "notices": [],
            },
            "format_version": "ge.harbor-dataset-manifest/v1",
            "apps": [],
            "conversion_failures": [],
            "objects": [],
            "tasks": [],
        }
    )


def row(
    version: str,
    *,
    revision: str = "revision",
    converter_version: str = "1",
) -> CanonicalDatasetPublication:
    """A row in the target's name and upstream scope."""
    return CanonicalDatasetPublication(
        dataset_id=uuid4(),
        name="example/dataset",
        version=version,
        source_revision_kind="opaque",
        source_revision_value=revision,
        manifest_format="ge.harbor-dataset-manifest/v1",
        converter_name="converter",
        converter_version=converter_version,
        converter_source_commit=None,
        converter_mapping_digest=MAPPING,
        harbor_version="1",
        harbor_source_commit=None,
        source_upstream="urn:dataset:example",
    )


def test_selects_highest_strictly_older_compatible_release() -> None:
    """Version tuples order 2.10 after 2.9 and exclude equal and future rows."""
    from ge_orchestrator.dataset_predecessor import _select_predecessor

    expected = row("2.10.0")
    assert (
        _select_predecessor(
            [
                row("2.9.0"),
                row("2.10.1", converter_version="2"),
                row("2.11.0"),
                row("3.0.0"),
                row("2.10.2-rc.1"),
                expected,
            ],
            manifest("2.11.0"),
        )
        is expected
    )


def test_ambiguity_at_predecessor_version_chooses_full_path() -> None:
    """No tie break by revision, compatibility, nor database row order."""
    from ge_orchestrator.dataset_predecessor import _select_predecessor

    assert (
        _select_predecessor(
            [
                row("1.0.0"),
                row("1.0.1", revision="one"),
                row("1.0.1", revision="two", converter_version="2"),
            ],
            manifest("1.0.2"),
        )
        is None
    )


@pytest.mark.parametrize("target", ["1.0.0", "1.0.1-rc.1"])
def test_no_orderable_predecessor_chooses_full_path(target: str) -> None:
    """An equal or newer row cannot become a reusable base."""
    from ge_orchestrator.dataset_predecessor import _select_predecessor

    assert _select_predecessor([row("1.0.0"), row("1.0.1")], manifest(target)) is None


@pytest.mark.parametrize(
    ("key", "mismatch"),
    [
        ("manifest_format", "ge.harbor-dataset-manifest/v2"),
        ("converter_name", "other-converter"),
        ("converter_version", "2"),
        ("converter_source_commit", "a" * 40),
        ("converter_mapping_digest", "sha256:" + "b" * 64),
        ("harbor_version", "2"),
        ("harbor_source_commit", "a" * 40),
    ],
)
def test_each_incompatible_predecessor_field_yields_full(
    key: str, mismatch: str
) -> None:
    """Each recorded compatibility key independently controls selection."""
    from ge_orchestrator.dataset_predecessor import _select_predecessor

    candidate = row("1.0.0")
    target = manifest("1.0.1")
    assert _select_predecessor([candidate], target) is candidate
    setattr(candidate, key, mismatch)
    assert _select_predecessor([candidate], target) is None


@pytest.mark.parametrize("replay", [False, True])
async def test_missing_recorded_pin_fails_before_inventory_or_commit(
    replay: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery must reject the same invalid pin that would break mandatory replay."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, Mock

    from temporalio.exceptions import ApplicationError

    from ge_api.db.tables import DatasetPipelineRun
    from ge_api.services.dataset_upload_inventory import UploadInventory
    from ge_api.services.harbor_dataset_import import ImportLimits
    from ge_core.ports.storage import InventoryStorage
    from ge_orchestrator.dataset_predecessor import PredecessorCheckingPublisher

    run = DatasetPipelineRun(
        run_id=uuid4(),
        created_at=datetime.now(UTC),
        manifest_digest=MAPPING,
        reuse_base_decided=True,
        reuse_base_dataset_id=uuid4(),
        reuse_base_manifest_digest="sha256:" + "b" * 64,
    )
    scope = Mock(return_value=AsyncMock())
    missing = Mock()
    missing.one_or_none.return_value = None
    scope.return_value.__aenter__.return_value.execute.return_value = missing
    recovered = AsyncMock(return_value=frozenset({MAPPING}))
    monkeypatch.setattr(UploadInventory, "recover", recovered)
    publisher = PredecessorCheckingPublisher(
        Mock(), scope, Mock(spec=InventoryStorage), ImportLimits(), run, replay
    )
    with pytest.raises(ApplicationError, match="pipeline_reuse_base_invalid"):
        await publisher.prepare_reuse(manifest("2.0.0"), MAPPING)
    recovered.assert_not_awaited()
