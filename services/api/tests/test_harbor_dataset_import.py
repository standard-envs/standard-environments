from __future__ import annotations

import asyncio
import builtins
import dataclasses
import errno
import hashlib
import importlib
import json
import os
import shutil
import stat
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any
from uuid import UUID

import pytest
import requests
import sqlalchemy as sa

# Re-exported in the redundant-alias form (`x as x`) so a test parameter of the
# same name does not read as a redefinition of the import it resolves against.
from harbor_dataset_test_support import (
    COMPONENT_SLUG,
    PRIVATE_AGGREGATE_TABLES,
    PRIVATE_SLUG,
    BlockingVerifiedStorage,
    CanonicalFixture,
    FailingStorage,
    ForgetfulStorage,
    LockRecorder,
    PublisherFactory,
    RecordingStorage,
    ReviewedComponent,
    WrongReceiptStorage,
    admin_principal,
    canonical_publication_count,
    import_attempt_rows,
    imported_task_count,
    insert_reviewed_component,
    private_app_count,
    publisher_for_session,
    read_canonical_projection,
    seed_legacy_dataset,
    seed_open_new_task_draft,
    session_scope_for,
    snapshot_private_rows,
    snapshot_publication_rows,
    valid_storage,
    write_base_fixture,
    write_redescribed_fixture,
)
from harbor_dataset_test_support import canonical_app_fixture as canonical_app_fixture
from harbor_dataset_test_support import canonical_app_import as canonical_app_import
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import canonical_importer as canonical_importer
from harbor_dataset_test_support import canonical_location as canonical_location
from harbor_dataset_test_support import (
    canonical_private_app_fixture as canonical_private_app_fixture,
)
from harbor_dataset_test_support import (
    canonical_private_app_import as canonical_private_app_import,
)
from harbor_dataset_test_support import (
    canonical_private_app_importer as canonical_private_app_importer,
)
from harbor_dataset_test_support import canonical_root as canonical_root
from harbor_dataset_test_support import canonical_storage as canonical_storage
from harbor_dataset_test_support import (
    canonical_two_task_fixture as canonical_two_task_fixture,
)
from harbor_dataset_test_support import (
    canonical_two_task_import as canonical_two_task_import,
)
from harbor_dataset_test_support import lock_recorder as lock_recorder
from harbor_dataset_test_support import manifest_digest as manifest_digest
from harbor_dataset_test_support import private_location as private_location
from harbor_dataset_test_support import (
    private_manifest_digest as private_manifest_digest,
)
from harbor_dataset_test_support import publisher as publisher
from harbor_dataset_test_support import publisher_factory as publisher_factory
from harbor_dataset_test_support import recording_storage as recording_storage
from harbor_dataset_test_support import (
    reviewed_canonical_component as reviewed_canonical_component,
)
from harbor_dataset_test_support import (
    reviewed_private_fixture_catalog as reviewed_private_fixture_catalog,
)
from harbor_dataset_test_support import snapshot_parent as snapshot_parent
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Base,
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    ImportAttempt,
    TaskTaxonomyTerm,
    ValidityGateResult,
)
from ge_api.db.tables import Task as TaskRow
from ge_api.services import harbor_dataset_publish as publisher_module
from ge_api.services.bundles import IngestResult, harbor_content_digest, parse_bundle
from ge_api.services.harbor_dataset_curate import (
    MANIFEST_NAME,
    write_manifest,
    write_object,
)
from ge_api.services.harbor_dataset_import import (
    AppRecord,
    DatasetIdentity,
    HarborDatasetImporter,
    ImportLimits,
    LocalManifestReader,
    ManifestLocation,
    ValidatedDatasetImport,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    PublicationPrecheck,
    PublicationRefused,
    UploadedDataset,
)
from ge_api.services.image_spec import directory_digest
from ge_core.layer_manifest import (
    LayerEntry,
    digest_bytes,
    encode_layer_manifest,
)
from ge_core.models.catalog import SecurityReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.task_taxonomy import (
    OPENROUTER_JEV_MODEL,
    OPENROUTER_TAXONOMY_PROVIDER,
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TAXONOMY_REPORT_FORMAT,
)

MODULE_NAME = "ge_api.services.harbor_dataset_import"
DATASET_ROOT = Path(__file__).parent / "data/harbor-dataset-v1"
DEFAULT_MANIFEST_PATH = PurePosixPath(MANIFEST_NAME)
MANIFEST_DIGEST = (
    "sha256:5cd193eafbf36d23af685f5730e05860a2bca27ea1bb23e094ad3569d2a2bc4c"
)
BUNDLE_DIGEST = (
    "sha256:638c7deba679fda95eed1e8ad2d736dea5875f140a53d7e6b95ff6b46279ef0f"
)
LAYER_DIGEST = "sha256:6aab2fb9d053d66a92a3e9e3c246c4de042c1b48ffef407f19bb3eafe5771ac6"
EVIDENCE_DIGEST = (
    "sha256:2d8968973950b9c4bc3ca7ddcd59427205499371d6c2613505c840b9e9858cdb"
)
SECRET_CANARY = "TICKET116_SECRET_CANARY_VALUE"


def harbor_dataset_module() -> ModuleType:
    try:
        return importlib.import_module(MODULE_NAME)
    except ModuleNotFoundError as exc:
        if exc.name == MODULE_NAME:
            pytest.fail(
                "ticket 116 M1 is missing ge_api.services.harbor_dataset_import",
                pytrace=False,
            )
        raise


def _object_path(root: Path, digest: str) -> Path:
    hexdigest = digest.removeprefix("sha256:")
    return root / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest


def _copy_dataset(tmp_path: Path) -> Path:
    target = tmp_path / "dataset"
    shutil.copytree(DATASET_ROOT, target)
    return target


def _manifest(root: Path) -> dict[str, Any]:
    return json.loads((root / MANIFEST_NAME).read_bytes())


def _write_manifest(
    root: Path, document: dict[str, Any] | None = None, *, raw: bytes | None = None
) -> str:
    """Write a manifest the production writer's way, or exactly these bytes.

    The `raw` arm exists for the tests that need a manifest which is *not*
    canonical -- that is the thing under test there, so it cannot go through
    the canonical writer. Everything else does, because a second canonical
    serialiser in the test file is a second answer to "what are the manifest
    bytes", and the digest every publication pins is taken over them.
    """
    if raw is None:
        assert document is not None
        return write_manifest(root, document)
    (root / MANIFEST_NAME).write_bytes(raw)
    return digest_bytes(raw)


def _admin() -> Principal:
    return Principal(
        user_id="fixture-admin", role=Role.ADMIN, display_name="Fixture Admin"
    )


def _contributor() -> Principal:
    return Principal(
        user_id="fixture-contributor",
        role=Role.CONTRIBUTOR,
        display_name="Fixture Contributor",
    )


def _importer(
    module: ModuleType,
    *,
    principal: Principal | None = None,
    limits: object | None = None,
    snapshot_parent: Path | None = None,
    secret_canaries: tuple[str, ...] = (),
) -> object:
    kwargs: dict[str, object] = {
        "principal": principal or _admin(),
        "reader": module.LocalManifestReader(),
        "publisher": module.RejectingDatasetPublisher(),
        "limits": limits or module.ImportLimits(),
        "secret_canaries": secret_canaries,
    }
    if snapshot_parent is not None:
        kwargs["snapshot_parent"] = snapshot_parent
    return module.HarborDatasetImporter(**kwargs)


async def _run(
    root: Path | str,
    *,
    expected_digest: str | None = None,
    principal: Principal | None = None,
    limits: object | None = None,
    snapshot_parent: Path | None = None,
    manifest: PurePosixPath = DEFAULT_MANIFEST_PATH,
    secret_canaries: tuple[str, ...] = (),
) -> object:
    module = harbor_dataset_module()
    importer = _importer(
        module,
        principal=principal,
        limits=limits,
        snapshot_parent=snapshot_parent,
        secret_canaries=secret_canaries,
    )
    return await importer.import_harbor_dataset(
        module.ManifestLocation(root=root, manifest=manifest),
        expected_digest or MANIFEST_DIGEST,
        dry_run=True,
    )


def _diagnostic_codes(report: object) -> list[str]:
    return [item.code for item in report.diagnostics]


def _assert_terminal(report: object, status: str, code: str | None = None) -> None:
    assert report.status == status
    if code is not None:
        assert code in _diagnostic_codes(report)


def test_default_import_limits_do_not_cap_dataset_task_count() -> None:
    assert ImportLimits().max_tasks is None


def test_fixture_has_every_closed_v1_field_and_measured_inventory() -> None:
    document = _manifest(DATASET_ROOT)
    assert set(document) == {
        "apps",
        "conversion_failures",
        "converter",
        "dataset",
        "format_version",
        "harbor",
        "objects",
        "provenance",
        "tasks",
    }
    assert set(document["dataset"]) == {
        "description",
        "name",
        "source_revision",
        "version",
    }
    assert set(document["converter"]) == {
        "mapping_digest",
        "name",
        "source_commit",
        "version",
    }
    assert set(document["harbor"]) == {"source_commit", "version"}
    assert set(document["provenance"]) == {
        "license_expression",
        "license_source",
        "notices",
        "source_digest",
        "upstream",
    }
    assert document["format_version"] == "ge.harbor-dataset-manifest/v1"
    assert document["apps"] == []
    assert document["conversion_failures"] == []
    assert len(document["tasks"]) == 1
    task = document["tasks"][0]
    assert set(task) == {
        "app_identities",
        "bundle_digest",
        "bundle_manifest_digest",
        "bundle_path",
        "conversion",
        "harbor_name",
        "ordinal",
        "resources",
        "source_task_id",
        "topology",
        "validation",
    }
    assert task["ordinal"] == 0
    assert task["app_identities"] == []
    assert task["resources"] == {
        "file_count": 5,
        "logical_bytes": 639,
        "max_file_bytes": 284,
    }
    assert task["topology"] == {
        "criterion_count": 0,
        "dimensions": [],
        "environment_type": "docker",
        "step_count": 1,
        "verifier_environment_mode": "separate",
    }
    assert [item["digest"] for item in document["objects"]] == sorted(
        item["digest"] for item in document["objects"]
    )
    assert len(document["objects"]) == 7
    assert (
        sum(
            item["size_bytes"] for item in document["objects"] if item["kind"] == "blob"
        )
        == 639
    )


def test_fixture_bundle_is_accepted_by_existing_parser_and_digest() -> None:
    document = _manifest(DATASET_ROOT)
    task = document["tasks"][0]
    bundle = DATASET_ROOT / task["bundle_path"]

    metadata = parse_bundle(bundle)

    assert metadata.schema_valid is True
    assert metadata.qualified_name == task["harbor_name"] == "fixture/minimal-no-app"
    assert metadata.app_slugs == []
    assert harbor_content_digest(bundle) == task["bundle_digest"] == BUNDLE_DIGEST


async def test_valid_exact_manifest_returns_dry_run_valid() -> None:
    report = await _run(DATASET_ROOT)

    assert report.status == "dry_run_valid"
    assert report.manifest_digest == MANIFEST_DIGEST
    assert report.format_version == "ge.harbor-dataset-manifest/v1"
    assert report.dataset_identity == (
        "fixture/ticket116-minimal",
        "1.0.0",
        "sha256",
        "38e55cd12418088f565b565776363c05646a8c8662590f1c3f507b947c53b5ea",
    )
    assert report.task_total == 1
    assert report.app_total == 0
    assert not report.diagnostics


async def test_expected_digest_is_checked_before_json_parse_or_member_io(
    tmp_path: Path,
) -> None:
    root = _copy_dataset(tmp_path)
    (root / "tasks").rename(root / "members-must-not-open")
    (root / MANIFEST_NAME).write_bytes(b"not json\n")

    report = await _run(root, expected_digest="sha256:" + "0" * 64)

    _assert_terminal(report, "refused", "manifest_digest_mismatch")
    assert _diagnostic_codes(report) == ["manifest_digest_mismatch"]


async def test_snapshot_storage_exhaustion_is_reported_as_resource_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ENOSPC/EDQUOT while materialising the snapshot copy is a storage limit,
    not a manifest defect. apex-agents-v1.1 (60 GB logical over 7.9 GB unique,
    2026-09-10) was refused as a bare `manifest_schema_invalid` when the
    default /tmp snapshot parent (a quota'd tmpfs) filled up."""
    root = _copy_dataset(tmp_path)
    module = harbor_dataset_module()

    def _full(fd: int, data: bytes) -> None:
        raise OSError(errno.EDQUOT, "Disk quota exceeded")

    monkeypatch.setattr(module, "_write_all", _full)
    snapshot_parent = tmp_path / "snapshots"
    snapshot_parent.mkdir()
    report = await _run(root, snapshot_parent=snapshot_parent)
    assert report.status == "refused"
    assert _diagnostic_codes(report) == ["resource_limit"]
    diagnostic = report.diagnostics[0]
    assert diagnostic.record_kind == "storage"
    assert "EDQUOT" in diagnostic.detail
    assert "/" not in diagnostic.detail.split("snapshot storage")[-1]  # no path leaks


@pytest.mark.parametrize(
    "case",
    [
        "duplicate_key",
        "float",
        "nan",
        "bom",
        "trailing_space",
        "unsupported_version",
        "unknown_key",
        "reserved_key",
    ],
)
async def test_manifest_format_is_versioned_and_closed(
    tmp_path: Path, case: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    raw: bytes | None = None
    expected_status = "refused"
    expected_code = "manifest_schema_invalid"
    if case == "duplicate_key":
        original = (root / MANIFEST_NAME).read_bytes()
        raw = original.replace(b'{"apps":[]', b'{"apps":[],"apps":[]', 1)
    elif case == "float":
        original = (root / MANIFEST_NAME).read_bytes()
        raw = original.replace(b'"ordinal":0', b'"ordinal":0.5', 1)
    elif case == "nan":
        original = (root / MANIFEST_NAME).read_bytes()
        raw = original.replace(b'"ordinal":0', b'"ordinal":NaN', 1)
    elif case == "bom":
        raw = b"\xef\xbb\xbf" + (root / MANIFEST_NAME).read_bytes()
    elif case == "trailing_space":
        raw = (root / MANIFEST_NAME).read_bytes() + b" "
    elif case == "unsupported_version":
        document["format_version"] = "ge.harbor-dataset-manifest/v2"
        expected_status = "unsupported"
        expected_code = "unsupported_manifest_version"
    elif case == "unknown_key":
        document["future_extension"] = True
    elif case == "reserved_key":
        document["visibility"] = "shared"
    digest = _write_manifest(root, document, raw=raw)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, expected_status, expected_code)


def _cross_field_mutation(document: dict[str, Any], case: str) -> None:
    task = document["tasks"][0]
    if case == "missing_object_ref":
        document["objects"] = [
            item
            for item in document["objects"]
            if item["digest"] != task["bundle_manifest_digest"]
        ]
    elif case == "missing_app_ref":
        task["app_identities"] = ["missing-app"]
    elif case == "duplicate_task_identity":
        document["tasks"].append(dict(task))
    elif case == "duplicate_object_digest":
        document["objects"].append(dict(document["objects"][0]))
    elif case == "object_order":
        document["objects"].reverse()
    elif case == "ordinal_order":
        task["ordinal"] = 1
    elif case == "source_overlap":
        document["conversion_failures"] = [
            {
                "category": "converter_crash",
                "diagnostic_digest": EVIDENCE_DIGEST,
                "source_task_id": task["source_task_id"],
            }
        ]
    elif case == "duplicate_dimension":
        task["topology"]["dimensions"] = ["quality", "quality"]
    elif case == "topology_mismatch":
        task["topology"]["step_count"] = 2
    else:
        raise AssertionError(case)


@pytest.mark.parametrize(
    "case,code",
    [
        ("missing_object_ref", "manifest_schema_invalid"),
        ("missing_app_ref", "manifest_schema_invalid"),
        ("duplicate_task_identity", "manifest_schema_invalid"),
        ("duplicate_object_digest", "manifest_schema_invalid"),
        ("object_order", "manifest_schema_invalid"),
        ("ordinal_order", "manifest_schema_invalid"),
        ("source_overlap", "manifest_schema_invalid"),
        ("duplicate_dimension", "manifest_schema_invalid"),
        ("topology_mismatch", "task_digest_mismatch"),
    ],
)
async def test_cross_field_references_order_duplicates_and_topology_are_closed(
    tmp_path: Path, case: str, code: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    _cross_field_mutation(document, case)
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", code)


@pytest.mark.parametrize(
    "missing_field",
    [None, "file_count", "logical_bytes", "max_file_bytes"],
)
async def test_task_resources_require_the_closed_complete_shape(
    tmp_path: Path, missing_field: str | None
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    resources = document["tasks"][0]["resources"]
    if missing_field is None:
        document["tasks"][0].pop("resources")
    else:
        resources.pop(missing_field)
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


async def test_task_resources_reject_unknown_fields(tmp_path: Path) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    document["tasks"][0]["resources"]["compressed_bytes"] = 1
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


@pytest.mark.parametrize("field", ["file_count", "logical_bytes", "max_file_bytes"])
async def test_task_resources_reject_negative_values(
    tmp_path: Path, field: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    document["tasks"][0]["resources"][field] = -1
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


@pytest.mark.parametrize(
    "field,value",
    [
        ("file_count", 100_001),
        ("logical_bytes", 8 * 1024**3 + 1),
        ("max_file_bytes", 4 * 1024**3 + 1),
    ],
)
async def test_declared_task_resources_over_m1_limits_fail_before_member_io(
    tmp_path: Path, field: str, value: int
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    document["tasks"][0]["resources"][field] = value
    if field == "max_file_bytes":
        document["tasks"][0]["resources"]["logical_bytes"] = value
    digest = _write_manifest(root, document)
    (root / "tasks").rename(root / "members-must-not-open")

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "resource_limit")


def _append_second_task_declaration(document: dict[str, Any]) -> None:
    second = json.loads(json.dumps(document["tasks"][0]))
    second["ordinal"] = 1
    second["source_task_id"] = "minimal-no-app-2"
    second["harbor_name"] = "fixture/minimal-no-app-2"
    second["bundle_path"] = "tasks/minimal-no-app-2"
    document["tasks"].append(second)


@pytest.mark.parametrize(
    "limit_name,limit_value",
    [("max_files_per_job", 9), ("max_job_bytes", 1_277)],
)
async def test_job_resource_limits_use_exact_sums_before_member_io(
    tmp_path: Path, limit_name: str, limit_value: int
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    _append_second_task_declaration(document)
    digest = _write_manifest(root, document)
    (root / "tasks").rename(root / "members-must-not-open")
    module = harbor_dataset_module()
    limits = module.ImportLimits(**{limit_name: limit_value})

    report = await _run(root, expected_digest=digest, limits=limits)

    _assert_terminal(report, "refused", "resource_limit")


@pytest.mark.parametrize(
    "field,value",
    [("file_count", 4), ("logical_bytes", 638), ("max_file_bytes", 283)],
)
async def test_declared_resources_must_match_snapshotted_task_and_layer_manifest(
    tmp_path: Path, field: str, value: int
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    document["tasks"][0]["resources"][field] = value
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "resource_summary_mismatch")


async def test_manifest_binds_every_task_digest(tmp_path: Path) -> None:
    root = _copy_dataset(tmp_path)
    instruction = root / "tasks/minimal-no-app/instruction.md"
    instruction.write_bytes(
        instruction.read_bytes() + b"changed after snapshot declaration\n"
    )

    report = await _run(root)

    _assert_terminal(report, "refused", "task_digest_mismatch")
    assert report.manifest_digest == MANIFEST_DIGEST


async def test_publisher_receives_one_typed_validated_dataset_import(
    tmp_path: Path,
) -> None:
    root = _copy_dataset(tmp_path)
    snapshot_parent = tmp_path / "snapshots"
    snapshot_parent.mkdir()
    captured: dict[str, object] = {}

    class CapturingPublisher:
        async def publish(self, validated: object) -> object:
            # The importer fail-closes the private snapshot root as soon as
            # `publish` returns, on every path, so a publisher must consume
            # whatever it needs from the snapshot synchronously in here.
            captured["validated"] = validated
            captured["manifest_bytes"] = validated.manifest_bytes
            captured["manifest_digest"] = validated.manifest_digest
            captured["task_ordinals"] = [
                item.record.ordinal for item in validated.tasks
            ]
            captured["task_snapshot_name"] = validated.tasks[0].snapshot.name
            captured["components"] = validated.components
            captured["object_kinds"] = [item.record.kind for item in validated.objects]
            captured["object_bytes"] = validated.objects[0].snapshot.read_bytes()
            return harbor_dataset_module().ImportReport(
                "accepted",
                MANIFEST_DIGEST,
                "ge.harbor-dataset-manifest/v1",
                (
                    "fixture/ticket116-minimal",
                    "1.0.0",
                    "sha256",
                    "38e55cd12418088f565b565776363c05646a8c8662590f1c3f507b947c53b5ea",
                ),
                1,
                0,
                (),
            )

    module = harbor_dataset_module()
    importer = module.HarborDatasetImporter(
        principal=_admin(),
        reader=module.LocalManifestReader(),
        publisher=CapturingPublisher(),
        limits=module.ImportLimits(),
        snapshot_parent=snapshot_parent,
    )
    report = await importer.import_harbor_dataset(
        module.ManifestLocation(root=root), MANIFEST_DIGEST
    )

    assert report.status == "accepted"
    assert isinstance(captured["validated"], module.ValidatedDatasetImport)
    assert captured["manifest_bytes"] == (root / MANIFEST_NAME).read_bytes()
    assert captured["manifest_digest"] == MANIFEST_DIGEST
    assert captured["task_ordinals"] == [0]
    assert captured["task_snapshot_name"] == "minimal-no-app"
    assert captured["components"] == ()
    assert captured["object_kinds"] == ["evidence"]
    assert captured["object_bytes"] == _object_path(root, EVIDENCE_DIGEST).read_bytes()
    # The importer fail-closes the private snapshot root on every exit path,
    # including a successful publish.
    assert list(snapshot_parent.iterdir()) == []


@pytest.mark.parametrize("failure", ["job_budget", "disk_full"])
async def test_limits_hit_inside_publish_still_refuse_as_resource_limit(
    tmp_path: Path, failure: str
) -> None:
    root = _copy_dataset(tmp_path)

    class LimitedPublisher:
        """Runs past the job budget, or finds the staging disk full."""

        async def publish(self, validated: object) -> object:
            """Hit the chosen limit instead of publishing."""
            if failure == "disk_full":
                raise OSError(errno.ENOSPC, "No space left on device")
            await asyncio.sleep(30)
            raise AssertionError("job budget never expired")

    module = harbor_dataset_module()
    importer = module.HarborDatasetImporter(
        principal=_admin(),
        reader=module.LocalManifestReader(),
        publisher=LimitedPublisher(),
        limits=module.ImportLimits(job_timeout_seconds=1.0),
    )
    report = await importer.import_harbor_dataset(
        module.ManifestLocation(root=root), MANIFEST_DIGEST
    )

    assert report.status == "refused"
    assert _diagnostic_codes(report) == ["resource_limit"]


@pytest.mark.parametrize(
    "root_value,manifest_path",
    [
        ("https://example.invalid/dataset", PurePosixPath(MANIFEST_NAME)),
        ("gs://bucket/dataset", PurePosixPath(MANIFEST_NAME)),
        (DATASET_ROOT, PurePosixPath("../harbor-dataset-manifest.v1.json")),
        (DATASET_ROOT, PurePosixPath("nested/../../harbor-dataset-manifest.v1.json")),
    ],
)
async def test_manifest_location_is_local_only_and_cannot_traverse(
    root_value: Path | str, manifest_path: PurePosixPath
) -> None:
    report = await _run(root_value, manifest=manifest_path)

    _assert_terminal(report, "refused", "path_forbidden")


@pytest.mark.parametrize(
    "forbidden_path",
    [
        "../minimal-no-app",
        "/tmp/minimal-no-app",
        "tasks//minimal-no-app",
        "tasks/./minimal-no-app",
        "tasks\\minimal-no-app",
        "tasks/minimal-no-app/",
    ],
)
async def test_bundle_paths_reject_traversal_absolute_and_alias_spellings(
    tmp_path: Path, forbidden_path: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    document["tasks"][0]["bundle_path"] = forbidden_path
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "path_forbidden")


async def test_bundle_paths_must_be_prefix_disjoint(tmp_path: Path) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    _append_second_task_declaration(document)
    document["tasks"][1]["harbor_name"] = "fixture/nested"
    document["tasks"][1]["bundle_path"] = "tasks/minimal-no-app/nested"
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


async def test_manifest_symlink_is_refused(tmp_path: Path) -> None:
    root = _copy_dataset(tmp_path)
    manifest = root / MANIFEST_NAME
    target = root / "manifest-target.json"
    manifest.rename(target)
    manifest.symlink_to(target.name)

    report = await _run(root)

    _assert_terminal(report, "refused", "path_forbidden")


async def test_bundle_member_symlink_is_refused(tmp_path: Path) -> None:
    root = _copy_dataset(tmp_path)
    member = root / "tasks/minimal-no-app/instruction.md"
    outside = root / "outside-instruction.md"
    outside.write_bytes(member.read_bytes())
    member.unlink()
    member.symlink_to(outside)

    report = await _run(root)

    _assert_terminal(report, "refused", "path_forbidden")


async def test_replaced_member_inode_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _copy_dataset(tmp_path)
    member = root / "tasks/minimal-no-app/instruction.md"
    replacement = root / "replacement.md"
    replacement.write_bytes(member.read_bytes().replace(b"fixture ok", b"fixture no"))
    target_inode = member.stat().st_ino
    module = harbor_dataset_module()
    real_read = os.read
    replaced = False

    def replace_after_read(fd: int, amount: int) -> bytes:
        nonlocal replaced
        chunk = real_read(fd, amount)
        if not replaced and os.fstat(fd).st_ino == target_inode:
            os.replace(replacement, member)
            replaced = True
        return chunk

    monkeypatch.setattr(module.os, "read", replace_after_read)
    report = await _run(root)

    assert replaced
    _assert_terminal(report, "refused", "member_replaced")


async def test_source_hardlink_mutation_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _copy_dataset(tmp_path)
    member = root / "tasks/minimal-no-app/instruction.md"
    alias = root / "hardlink-writer"
    os.link(member, alias)
    target_inode = member.stat().st_ino
    module = harbor_dataset_module()
    real_read = os.read
    mutated = False

    def mutate_after_read(fd: int, amount: int) -> bytes:
        nonlocal mutated
        chunk = real_read(fd, amount)
        if not mutated and os.fstat(fd).st_ino == target_inode:
            alias.write_bytes(alias.read_bytes() + b"mutated through hardlink\n")
            mutated = True
        return chunk

    monkeypatch.setattr(module.os, "read", mutate_after_read)
    report = await _run(root)

    assert mutated
    _assert_terminal(report, "refused", "member_replaced")


@pytest.mark.parametrize(
    "limit_name,limit_value",
    [
        ("max_manifest_bytes", 64),
        ("max_path_bytes", 8),
        ("max_string_bytes", 8),
        ("max_tasks", 0),
        ("max_files_per_task", 4),
        ("max_files_per_job", 4),
        ("max_file_bytes", 40),
        ("max_task_bytes", 638),
        ("max_job_bytes", 638),
        ("max_path_depth", 1),
        ("max_json_depth", 2),
    ],
)
async def test_manifest_path_string_task_file_byte_and_depth_limits_use_tiny_fixtures(
    limit_name: str, limit_value: int
) -> None:
    module = harbor_dataset_module()
    limits = module.ImportLimits(**{limit_name: limit_value})

    report = await _run(DATASET_ROOT, limits=limits)

    _assert_terminal(report, "refused", "resource_limit")


@pytest.mark.parametrize(
    "limit_name,limit_value",
    [("max_json_depth", 2), ("max_string_bytes", 8)],
)
async def test_json_limits_refuse_before_rfc8785_reserialization(
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    limit_value: int,
) -> None:
    module = harbor_dataset_module()

    def serializer_must_not_run(value: object) -> bytes:
        raise AssertionError("RFC8785 serializer ran before JSON resource limits")

    monkeypatch.setattr(module.rfc8785, "dumps", serializer_must_not_run)
    limits = module.ImportLimits(**{limit_name: limit_value})

    report = await _run(DATASET_ROOT, limits=limits)

    _assert_terminal(report, "refused", "resource_limit")


async def test_valid_canonical_manifest_still_reserializes_before_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = harbor_dataset_module()
    original = module.rfc8785.dumps
    calls: list[object] = []

    def observed(value: object) -> bytes:
        calls.append(value)
        return original(value)

    monkeypatch.setattr(module.rfc8785, "dumps", observed)

    report = await _run(DATASET_ROOT)

    assert report.status == "dry_run_valid"
    assert len(calls) == 1


async def test_manifest_limit_reader_requests_only_limit_plus_one_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = harbor_dataset_module()
    real_read = os.read
    requests: list[int] = []

    def tiny_fault_reader(fd: int, amount: int) -> bytes:
        requests.append(amount)
        if amount > 65:
            raise AssertionError(f"uncapped manifest read requested {amount} bytes")
        return real_read(fd, amount)

    monkeypatch.setattr(module.os, "read", tiny_fault_reader)
    report = await _run(DATASET_ROOT, limits=module.ImportLimits(max_manifest_bytes=64))

    _assert_terminal(report, "refused", "resource_limit")
    assert requests and max(requests) <= 65


def _secret_app(document: dict[str, Any]) -> dict[str, Any]:
    app = {
        "component": {
            "digest": "sha256:" + "1" * 64,
            "kind": "catalog_app",
            "layer_manifest_digest": "sha256:" + "2" * 64,
            "path": "components/secret-app",
            "resources": {
                "file_count": 1,
                "logical_bytes": 1,
                "max_file_bytes": 1,
            },
        },
        "definition": {
            "args": ["serve"],
            "command": "secret-app",
            "credentials": [
                {
                    "description": "API credential name only",
                    "env_var": "SECRET_APP_TOKEN",
                    "required": True,
                    "third_party_api": True,
                }
            ],
            "description": "Secret app fixture",
            "image_ref": None,
            "install_lines": ["pip install secret-app==1.0.0"],
            "is_stateful": False,
            "license_expression": "MIT",
            "name": "Secret App",
            "seed_data_digest": None,
            "source_commit": "1" * 40,
            "source_repo_url": "https://example.invalid/secret-app.git",
            "state_dump_command": None,
            "state_dump_path": None,
            "tools": [
                {
                    "description": None,
                    "is_destructive": False,
                    "name": "read_record",
                }
            ],
            "transport": "stdio",
            "url": None,
        },
        "identity": "secret-app",
        "slug": "secret-app",
        "version": "1.0.0",
    }
    document["apps"] = [app]
    document["tasks"][0]["app_identities"] = [app["identity"]]
    return app


def _add_valid_app(root: Path, document: dict[str, Any]) -> dict[str, Any]:
    app = _secret_app(document)
    component_root = root / app["component"]["path"]
    component_root.mkdir(parents=True)
    payload = b"ticket116 component fixture\n"
    component_file = component_root / "component.txt"
    component_file.write_bytes(payload)
    blob_digest = write_object(root, payload)
    layer_bytes = encode_layer_manifest(
        [
            LayerEntry(
                path="component.txt",
                digest=blob_digest,
                size=len(payload),
                mode=0o644,
            )
        ]
    )
    layer_digest = write_object(root, layer_bytes)
    app["component"] = {
        "digest": directory_digest(component_root),
        "kind": "catalog_app",
        "layer_manifest_digest": layer_digest,
        "path": "components/secret-app",
        "resources": {
            "file_count": 1,
            "logical_bytes": len(payload),
            "max_file_bytes": len(payload),
        },
    }
    document["objects"].extend(
        [
            {
                "content_type": None,
                "digest": blob_digest,
                "kind": "blob",
                "size_bytes": len(payload),
            },
            {
                "content_type": "application/vnd.ge.layer-manifest+json",
                "digest": layer_digest,
                "kind": "layered_manifest",
                "size_bytes": len(layer_bytes),
            },
        ]
    )
    document["objects"].sort(key=lambda item: item["digest"])
    return app


async def test_snapshot_paths_must_be_prefix_disjoint_across_tasks_and_apps(
    tmp_path: Path,
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    _add_valid_app(root, document)
    document["tasks"][0]["harbor_name"] = "fixture/components"
    document["tasks"][0]["bundle_path"] = "components"
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


@pytest.mark.parametrize("forbidden_key", ["value", "secret", "token", "default"])
async def test_credential_values_and_value_like_fields_are_refused_without_echo(
    tmp_path: Path, forbidden_key: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    app = _secret_app(document)
    app["definition"]["credentials"][0][forbidden_key] = SECRET_CANARY
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest, secret_canaries=(SECRET_CANARY,))

    _assert_terminal(report, "refused", "credential_value_forbidden")
    assert SECRET_CANARY not in repr(report)
    assert all(SECRET_CANARY not in item.detail for item in report.diagnostics)


@pytest.mark.parametrize(
    "smuggled",
    [
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "-----BEGIN RSA PRIVATE KEY-----",
        SECRET_CANARY,
    ],
)
async def test_private_key_and_configured_canary_smuggling_is_refused_and_redacted(
    tmp_path: Path, smuggled: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    app = _secret_app(document)
    app["definition"]["description"] = smuggled
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest, secret_canaries=(SECRET_CANARY,))

    _assert_terminal(report, "refused", "credential_value_forbidden")
    assert smuggled not in repr(report)
    assert all(smuggled not in item.detail for item in report.diagnostics)


#: Modules an already-converted import must never reach for, by name
#: wherever they live: the converter and source-adapter packages themselves,
#: and Temporal, which only the conversion workflow needs.
FORBIDDEN_IMPORT_FRAGMENTS = ("ge_adapter", "source_adapter", "converter", "temporal")


@contextmanager
def forbid_imports(modules: set[str]) -> Iterator[None]:
    """Fail if anything imports a source or converter dependency.

    Patched onto `builtins.__import__` rather than onto a module attribute so
    it also catches imports made from the worker threads `_offload` runs the
    blocking phases on -- which is where a lazily-imported adapter would
    actually surface.
    """
    real_import = builtins.__import__

    def guarded(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        lowered = name.lower()
        if name.partition(".")[0] in modules or any(
            fragment in lowered for fragment in FORBIDDEN_IMPORT_FRAGMENTS
        ):
            raise AssertionError(f"forbidden source/converter import: {name}")
        return real_import(name, globals, locals, fromlist, level)

    builtins.__import__ = guarded
    try:
        yield
    finally:
        builtins.__import__ = real_import


async def test_already_converted_dataset_imports_without_source_adapter(
    canonical_importer: HarborDatasetImporter,
    canonical_root: Path,
    manifest_digest: str,
    canonical_storage: ObjectStorage,
    session: AsyncSession,
) -> None:
    blocked_modules = {"git", "docker", "temporalio", "httpx"}
    with forbid_imports(blocked_modules):
        report = await canonical_importer.import_harbor_dataset(
            ManifestLocation(canonical_root), manifest_digest
        )

    assert report.status == "accepted"
    projection = await read_canonical_projection(
        session, report.dataset_identity, canonical_storage
    )
    assert projection.publication.manifest_digest == manifest_digest
    assert projection.dataset.task_count == report.task_total
    assert [member.ordinal for member in projection.tasks] == list(
        range(report.task_total)
    )
    assert [member.task_digest for member in projection.tasks] == [
        item.bundle_digest for item in projection.manifest.tasks
    ]


async def test_pipeline_keeps_taxonomy_null_when_bundle_and_dataset_have_none(
    canonical_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
    session: AsyncSession,
) -> None:
    publisher = publisher_factory(valid_storage())

    report = await publisher.publish(canonical_import)

    assert report.status == "accepted"
    task = await session.scalar(sa.select(TaskRow))
    assert task is not None
    assert task.domain is None
    assert task.category is None


async def test_canonical_publication_lands_benchmark_tasks_accepted(
    canonical_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
    session: AsyncSession,
) -> None:
    from ge_core.models.review import ReviewState
    from ge_core.models.task import TaskProvenance

    report = await publisher_factory(valid_storage()).publish(canonical_import)

    assert report.status == "accepted"
    task = await session.scalar(sa.select(TaskRow))
    assert task is not None
    assert task.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert task.state is ReviewState.ACCEPTED


async def test_taxonomy_report_must_match_validated_task_evidence_before_upload(
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = RecordingStorage(valid_storage())
    report = {
        "format_version": TAXONOMY_REPORT_FORMAT,
        "taxonomy_version": TAXONOMY_REGISTRY.version,
        "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
        "tasks": [
            {
                "harbor_name": task.record.harbor_name,
                "source_task_id": task.record.source_task_id,
                "evidence_digest": "sha256:" + "0" * 64,
                "provider": OPENROUTER_TAXONOMY_PROVIDER,
                "requested_model": OPENROUTER_JEV_MODEL,
                "resolved_model": OPENROUTER_JEV_MODEL,
                "fallback_reason": None,
                "assignments": [],
            }
            for task in canonical_import.tasks
        ],
    }
    publisher = PostgresDatasetPublisher(
        principal=admin_principal(users["admin"]),
        storage=storage,
        session_scope=session_scope_for(session),
        taxonomy_report=report,
        taxonomy_report_digest="sha256:" + "1" * 64,
    )
    original_to_thread = asyncio.to_thread
    offloaded: list[object] = []

    async def recording_to_thread(function, /, *args, **kwargs):
        offloaded.append(function)
        return await original_to_thread(function, *args, **kwargs)

    monkeypatch.setattr(publisher_module.asyncio, "to_thread", recording_to_thread)

    result = await publisher.publish(canonical_import)

    assert result.status == "refused"
    assert [item.code for item in result.diagnostics] == ["taxonomy_report_invalid"]
    assert storage.calls == []
    assert publisher_module._taxonomy_evidence_expectations in offloaded


async def test_canonical_publication_registers_dataset_taxonomy(
    tmp_path: Path,
    publisher_factory: PublisherFactory,
    session: AsyncSession,
) -> None:
    fixture = write_base_fixture(tmp_path / "canonical-taxonomy")
    manifest_path = fixture.root / MANIFEST_NAME
    document = json.loads(manifest_path.read_bytes())
    document["dataset"]["domain"] = "Healthcare"
    document["dataset"]["category"] = "Analysis"
    manifest_digest = write_manifest(fixture.root, document)
    publisher = publisher_factory(valid_storage())
    importer = HarborDatasetImporter(
        principal=_admin(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=ImportLimits(),
    )

    report = await importer.import_harbor_dataset(
        ManifestLocation(fixture.root), manifest_digest
    )

    assert report.status == "accepted"
    task = await session.scalar(sa.select(TaskRow))
    assert task is not None
    assert (task.domain, task.category) == ("Healthcare", "Analysis")
    terms = list(
        await session.scalars(
            sa.select(TaskTaxonomyTerm).order_by(
                TaskTaxonomyTerm.kind, TaskTaxonomyTerm.normalized_key
            )
        )
    )
    taxonomy = [
        (term.kind, term.normalized_key, term.canonical_label) for term in terms
    ]
    assert taxonomy == [
        ("category", "analysis", "Analysis"),
        ("domain", "healthcare", "Healthcare"),
    ]


async def test_invalid_member_aborts_dataset_publication(
    canonical_two_task_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    session: AsyncSession,
) -> None:
    second = canonical_two_task_fixture.root / "tasks" / "minimal-no-app-2"
    (second / "instruction.md").write_text("changed after manifest validation\n")
    storage = RecordingStorage(valid_storage())
    publisher = publisher_factory(storage)
    importer = HarborDatasetImporter(
        principal=_admin(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=ImportLimits(),
    )

    report = await importer.import_harbor_dataset(
        ManifestLocation(canonical_two_task_fixture.root),
        canonical_two_task_fixture.manifest_digest,
    )

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["task_digest_mismatch"]
    assert storage.calls == []
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0


async def test_late_index_failure_rolls_back_all_publication_rows(
    publisher_factory: PublisherFactory,
    canonical_two_task_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_index = publisher_module.index_prepared_bundle

    async def fail_after_final_index(*args: object, **kwargs: object) -> IngestResult:
        nonlocal calls
        result = await real_index(*args, **kwargs)
        calls += 1
        if calls == 2:
            raise sa.exc.SQLAlchemyError("injected final index failure")
        return result

    monkeypatch.setattr(
        publisher_module, "index_prepared_bundle", fail_after_final_index
    )
    publisher = publisher_factory(valid_storage())

    with pytest.raises(sa.exc.SQLAlchemyError, match="injected final index failure"):
        await publisher.publish(canonical_two_task_import)

    assert calls == 2
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0


async def test_authorization_happens_before_opening_dataset_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = harbor_dataset_module()

    def must_not_open(*args: object, **kwargs: object) -> int:
        raise AssertionError("dataset root opened before authorization")

    monkeypatch.setattr(module.os, "open", must_not_open)
    monkeypatch.setattr(Path, "open", must_not_open)
    importer = _importer(module, principal=_contributor())

    with pytest.raises(PermissionError):
        await importer.import_harbor_dataset(
            module.ManifestLocation(root=DATASET_ROOT), MANIFEST_DIGEST, dry_run=True
        )


async def test_cancellation_removes_mode_0700_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = harbor_dataset_module()
    snapshot_parent = tmp_path / "snapshots"
    snapshot_parent.mkdir()
    observed: list[Path] = []

    def cancel_from_parser(root: Path) -> object:
        snapshot = root.parent
        observed.append(snapshot)
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
        for path in root.rglob("*"):
            if path.is_file():
                assert path.stat().st_nlink == 1
        raise asyncio.CancelledError

    monkeypatch.setattr(module, "parse_bundle", cancel_from_parser)
    importer = _importer(module, snapshot_parent=snapshot_parent)

    with pytest.raises(asyncio.CancelledError):
        await importer.import_harbor_dataset(
            module.ManifestLocation(root=DATASET_ROOT), MANIFEST_DIGEST, dry_run=True
        )

    assert observed
    assert list(snapshot_parent.iterdir()) == []


async def test_dry_run_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    module = harbor_dataset_module()

    def forbidden_call(*args: object, **kwargs: object) -> Any:
        raise AssertionError("dry run constructed or called a forbidden dependency")

    forbidden_targets: list[tuple[object, str]] = []
    for imported_name, attributes in {
        "ge_api.db.session": ("session_scope", "get_engine"),
        "ge_core.adapters.factory": ("build_object_storage",),
        "subprocess": ("Popen", "run"),
        "socket": ("create_connection",),
    }.items():
        imported = importlib.import_module(imported_name)
        forbidden_targets.extend((imported, attribute) for attribute in attributes)
    for target, attribute in forbidden_targets:
        if hasattr(target, attribute):
            monkeypatch.setattr(target, attribute, forbidden_call)

    importer = _importer(module)

    report = await importer.import_harbor_dataset(
        module.ManifestLocation(root=DATASET_ROOT), MANIFEST_DIGEST, dry_run=True
    )

    assert report.status == "dry_run_valid"


class _ScandirOrder:
    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self._entries = entries

    def __enter__(self) -> object:
        return iter(self._entries)

    def __exit__(self, *args: object) -> None:
        return None


@pytest.mark.parametrize("order", ["reverse", "rotate"])
def test_snapshot_entries_are_bounded_and_lexical_independent_of_scandir_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    module = harbor_dataset_module()
    real_scandir = os.scandir

    def reordered(fd: int) -> _ScandirOrder:
        with real_scandir(fd) as scanner:
            entries = list(scanner)
        entries = entries[::-1] if order == "reverse" else entries[1:] + entries[:1]
        return _ScandirOrder(entries)

    monkeypatch.setattr(module.os, "scandir", reordered)
    limits = module.ImportLimits(max_entries_per_task=8, max_entries_per_job=8)
    reader = module.LocalManifestReader()
    root_fd = reader.open_root(DATASET_ROOT)
    snapshot_root = tmp_path / "snapshot"
    snapshot_root.mkdir(mode=0o700)
    try:
        snapshot = reader.snapshot_tree(
            root_fd,
            "tasks/minimal-no-app",
            snapshot_root,
            limits,
            module._JobCounters(),
        )
    finally:
        os.close(root_fd)

    paths = [entry.path for entry in snapshot.entries]
    assert paths == sorted(paths)
    assert len(paths) == 8
    assert snapshot.resources.file_count == 5


def test_a_stopped_reader_quits_a_snapshot_at_any_poll_with_nothing_left_open(
    tmp_path: Path,
) -> None:
    """The reader polls per copied entry and per read chunk, so a snapshot stops at
    whichever poll first says so, and closes every descriptor it opened."""
    module = harbor_dataset_module()
    source = tmp_path / "source"
    bundle = source / "bundle"
    (bundle / "empty-dir" / "deeper").mkdir(parents=True)
    (bundle / "empty.txt").write_bytes(b"")
    (bundle / "large.bin").write_bytes(b"x" * (3 * 1024 * 1024))
    polls: list[int] = []
    unstopped = module.LocalManifestReader(
        should_stop=lambda: polls.append(1) is None and False
    )
    root_fd = unstopped.open_root(source)
    try:
        whole = tmp_path / "whole"
        whole.mkdir(mode=0o700)
        unstopped.snapshot_tree(
            root_fd, "bundle", whole, module.ImportLimits(), module._JobCounters()
        )
        open_before = len(os.listdir("/proc/self/fd"))
        for stop_at in range(1, len(polls) + 1):
            asked: list[int] = []

            def stop_here(stop_at: int = stop_at, asked: list[int] = asked) -> bool:
                """Ask the snapshot to stop on poll `stop_at`."""
                asked.append(1)
                return len(asked) >= stop_at

            stopped = tmp_path / f"stopped-{stop_at}"
            stopped.mkdir(mode=0o700)
            with pytest.raises(module.ImportCancelled):
                module.LocalManifestReader(should_stop=stop_here).snapshot_tree(
                    root_fd,
                    "bundle",
                    stopped,
                    module.ImportLimits(),
                    module._JobCounters(),
                )
            assert len(asked) == stop_at
            assert len(os.listdir("/proc/self/fd")) == open_before, f"poll {stop_at}"
    finally:
        os.close(root_fd)

    # Four entries, the empty file's one read, and three 1 MiB chunks plus EOF.
    assert len(polls) == 4 + 1 + 4


def test_a_stopped_object_hash_raises_the_cancel_not_a_manifest_refusal(
    tmp_path: Path,
) -> None:
    """`read_object` reports a bad object as a manifest refusal; a stop is not one."""
    module = harbor_dataset_module()
    data = b"y" * (2 * 1024 * 1024)
    hexdigest = hashlib.sha256(data).hexdigest()
    folder = tmp_path / "objects" / "sha256" / hexdigest[:2] / hexdigest[2:4]
    folder.mkdir(parents=True)
    (folder / hexdigest).write_bytes(data)
    record = module.ObjectRecord(
        digest=f"sha256:{hexdigest}",
        size_bytes=len(data),
        content_type=None,
        kind="blob",
    )
    asked: list[int] = []
    reader = module.LocalManifestReader(
        should_stop=lambda: asked.append(1) is None and len(asked) >= 2
    )
    root_fd = reader.open_root(tmp_path)
    try:
        with pytest.raises(module.ImportCancelled):
            reader.read_object(root_fd, record, module.ImportLimits())
    finally:
        os.close(root_fd)

    assert len(asked) == 2


@pytest.mark.parametrize(
    "limits,extra_directory,expected_status",
    [
        ({"max_entries_per_task": 8, "max_entries_per_job": 8}, False, "dry_run_valid"),
        ({"max_entries_per_task": 8, "max_entries_per_job": 100}, True, "refused"),
        ({"max_entries_per_task": 100, "max_entries_per_job": 7}, False, "refused"),
    ],
)
async def test_entry_limits_count_empty_directories_separately_from_regular_files(
    tmp_path: Path,
    limits: dict[str, int],
    extra_directory: bool,
    expected_status: str,
) -> None:
    root = _copy_dataset(tmp_path)
    if extra_directory:
        (root / "tasks/minimal-no-app/empty-bomb").mkdir()
    module = harbor_dataset_module()

    report = await _run(root, limits=module.ImportLimits(**limits))

    assert _manifest(root)["tasks"][0]["resources"]["file_count"] == 5
    assert report.status == expected_status
    if expected_status == "refused":
        assert "resource_limit" in _diagnostic_codes(report)


@pytest.mark.parametrize("missing", ["layer_manifest_digest", "resources"])
async def test_app_component_requires_tree_layer_and_resource_fields(
    tmp_path: Path, missing: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    app = _secret_app(document)
    app["component"].pop(missing)
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


async def test_app_component_rejects_unknown_provider_fields(tmp_path: Path) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    app = _secret_app(document)
    app["component"]["object_url"] = "https://example.invalid/object"
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


async def test_valid_app_component_rederives_distinct_tree_layer_and_resources(
    tmp_path: Path,
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    app = _add_valid_app(root, document)
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    assert app["component"]["digest"] != app["component"]["layer_manifest_digest"]
    assert report.status == "dry_run_valid"


@pytest.mark.parametrize(
    "field,expected_code",
    [
        ("digest", "component_digest_mismatch"),
        ("layer_manifest_digest", "component_digest_mismatch"),
        ("resources", "resource_summary_mismatch"),
    ],
)
async def test_app_component_refuses_tree_layer_and_resource_mismatches(
    tmp_path: Path, field: str, expected_code: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    app = _add_valid_app(root, document)
    if field == "digest":
        app["component"][field] = "sha256:" + "f" * 64
    elif field == "layer_manifest_digest":
        app["component"][field] = LAYER_DIGEST
    else:
        app["component"][field] = {
            "file_count": 0,
            "logical_bytes": 0,
            "max_file_bytes": 0,
        }
    digest = _write_manifest(root, document)

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", expected_code)


def _add_diagnostic_object(root: Path, document: dict[str, Any]) -> None:
    payload = b'{"category":"converter_crash"}\n'
    digest = write_object(root, payload)
    document["objects"].append(
        {
            "content_type": "application/json",
            "digest": digest,
            "kind": "diagnostic",
            "size_bytes": len(payload),
        }
    )
    document["objects"].sort(key=lambda item: item["digest"])
    document["conversion_failures"] = [
        {
            "category": "converter_crash",
            "diagnostic_digest": digest,
            "source_task_id": "failed-source-task",
        }
    ]


@pytest.mark.parametrize("kind", ["blob", "layered_manifest", "evidence", "diagnostic"])
@pytest.mark.parametrize("fault", ["missing", "corrupt"])
async def test_every_declared_object_byte_is_verified_before_task_snapshots(
    tmp_path: Path, kind: str, fault: str
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    if kind == "diagnostic":
        _add_diagnostic_object(root, document)
    target_record = next(item for item in document["objects"] if item["kind"] == kind)
    target = _object_path(root, target_record["digest"])
    if fault == "missing":
        target.unlink()
    else:
        target.write_bytes(target.read_bytes() + b"corrupt")
    digest = _write_manifest(root, document)
    (root / "tasks").rename(root / "members-must-not-open")

    report = await _run(root, expected_digest=digest)

    _assert_terminal(report, "refused", "manifest_schema_invalid")


async def test_object_reader_uses_deterministic_descriptor_relative_keys_off_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = harbor_dataset_module()
    assert hasattr(module.LocalManifestReader, "read_object"), (
        "M1 reader has no descriptor-relative object byte reader"
    )
    original = module.LocalManifestReader.read_object
    loop_thread = threading.get_ident()
    threads: list[int] = []

    def observed(self: object, *args: object, **kwargs: object) -> object:
        threads.append(threading.get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(module.LocalManifestReader, "read_object", observed)

    report = await _run(DATASET_ROOT)

    assert report.status == "dry_run_valid"
    assert len(threads) == 7
    assert all(thread != loop_thread for thread in threads)


async def test_all_blocking_preflight_phases_run_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _copy_dataset(tmp_path)
    document = _manifest(root)
    _add_valid_app(root, document)
    digest = _write_manifest(root, document)
    module = harbor_dataset_module()
    loop_thread = threading.get_ident()
    seen: dict[str, list[int]] = {}

    def wrap(target: object, name: str) -> None:
        original = getattr(target, name)

        def observed(*args: object, **kwargs: object) -> object:
            seen.setdefault(name, []).append(threading.get_ident())
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, observed)

    wrap(module.LocalManifestReader, "open_root")
    wrap(module.LocalManifestReader, "read_manifest")
    wrap(module.LocalManifestReader, "snapshot_tree")
    for name in (
        "parse_bundle",
        "harbor_content_digest_from_entries",
        "_topology",
        "encode_layer_manifest",
        "directory_digest",
    ):
        wrap(module, name)
    original_rmtree = module.shutil.rmtree

    def observed_cleanup(*args: object, **kwargs: object) -> object:
        seen.setdefault("cleanup", []).append(threading.get_ident())
        return original_rmtree(*args, **kwargs)

    monkeypatch.setattr(module.shutil, "rmtree", observed_cleanup)

    report = await _run(root, expected_digest=digest)

    expected = {
        "open_root",
        "read_manifest",
        "snapshot_tree",
        "parse_bundle",
        "harbor_content_digest_from_entries",
        "_topology",
        "encode_layer_manifest",
        "directory_digest",
        "cleanup",
    }
    assert report.status == "dry_run_valid"
    assert expected <= seen.keys()
    assert all(thread != loop_thread for threads in seen.values() for thread in threads)


async def test_cancellation_waits_for_sync_writer_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = harbor_dataset_module()
    snapshot_parent = tmp_path / "snapshots"
    snapshot_parent.mkdir()
    started = threading.Event()
    finished = threading.Event()
    original_snapshot = module.LocalManifestReader.snapshot_tree
    original_rmtree = module.shutil.rmtree

    def slow_snapshot(self: object, *args: object, **kwargs: object) -> object:
        snapshot = original_snapshot(self, *args, **kwargs)
        for path in snapshot.path.rglob("*"):
            if path.is_dir():
                assert stat.S_IMODE(path.stat().st_mode) == 0o700
            elif path.is_file():
                assert path.stat().st_nlink == 1
        started.set()
        time.sleep(0.05)
        finished.set()
        return snapshot

    def guarded_cleanup(*args: object, **kwargs: object) -> object:
        assert finished.is_set(), "cleanup raced the snapshot writer"
        return original_rmtree(*args, **kwargs)

    monkeypatch.setattr(module.LocalManifestReader, "snapshot_tree", slow_snapshot)
    monkeypatch.setattr(module.shutil, "rmtree", guarded_cleanup)
    importer = _importer(module, snapshot_parent=snapshot_parent)
    running = asyncio.create_task(
        importer.import_harbor_dataset(
            module.ManifestLocation(root=DATASET_ROOT), MANIFEST_DIGEST, dry_run=True
        )
    )
    while not started.is_set() and not running.done():
        await asyncio.sleep(0.001)
    assert started.is_set()

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert finished.is_set()
    assert list(snapshot_parent.iterdir()) == []


async def test_cancellation_while_the_snapshot_root_is_created_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel that lands while the worker thread runs mkdtemp still removes it."""
    module = harbor_dataset_module()
    snapshot_parent = tmp_path / "snapshots"
    snapshot_parent.mkdir()
    created = threading.Event()
    release = threading.Event()
    original_create = module._create_snapshot_root

    def slow_create(parent: Path | None) -> Path:
        root = original_create(parent)
        created.set()
        release.wait(5)
        return root

    monkeypatch.setattr(module, "_create_snapshot_root", slow_create)
    importer = _importer(module, snapshot_parent=snapshot_parent)
    running = asyncio.create_task(
        importer.import_harbor_dataset(
            module.ManifestLocation(root=DATASET_ROOT), MANIFEST_DIGEST, dry_run=True
        )
    )
    while not created.is_set() and not running.done():
        await asyncio.sleep(0.001)
    assert created.is_set()

    running.cancel()
    await asyncio.sleep(0.01)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert list(snapshot_parent.iterdir()) == []


async def test_cleanup_errors_are_not_silently_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = harbor_dataset_module()

    def refused_cleanup(*args: object, **kwargs: object) -> None:
        assert kwargs.get("ignore_errors") is not True
        raise OSError("cleanup failed")

    monkeypatch.setattr(module.shutil, "rmtree", refused_cleanup)

    with pytest.raises(OSError, match="cleanup failed"):
        await _run(DATASET_ROOT, snapshot_parent=tmp_path)


# -- M2 verified uploads ------------------------------------------------------
#
# Every assertion below is about the receipt storage hands back, not about the
# bytes we sent. A publisher that trusted its own inputs would pass a digest
# check it performed against itself; the only check worth making is that what
# the store says it holds is what the manifest declared.


async def test_manifest_task_component_upload_receipts_equal_declarations(
    publisher: PostgresDatasetPublisher,
    canonical_app_import: ValidatedDatasetImport,
    recording_storage: RecordingStorage,
    reviewed_canonical_component: ReviewedComponent,
) -> None:
    precheck = await publisher.precheck(canonical_app_import)
    uploaded = await publisher.upload(canonical_app_import, precheck)

    assert recording_storage.calls == [
        "put_bytes",
        "put_dir_layered",
        "put_dir_layered",
        "put_file",
    ]
    assert (
        uploaded.tasks[0].digest == canonical_app_import.tasks[0].record.bundle_digest
    )
    assert (
        uploaded.tasks[0].archive_digest
        == canonical_app_import.tasks[0].record.bundle_manifest_digest
    )
    assert (
        uploaded.components[0].layer_manifest_digest
        == canonical_app_import.components[0].record.component.layer_manifest_digest
    )
    assert uploaded.objects[0].digest == canonical_app_import.objects[0].record.digest


async def test_upload_verifies_reviewed_and_private_component_receipts(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """Both component trees go to CAS through the identical path.

    A private component is not a lesser object: its bytes are content-
    addressed and its receipt is checked against the manifest's declared
    layer digest exactly like a reviewed one, because the dataset's tasks
    will materialize from it.
    """
    storage = RecordingStorage(valid_storage())
    publisher = publisher_for_session(session, users["admin"], storage=storage)
    precheck = await publisher.precheck(canonical_private_app_import)

    uploaded = await publisher.upload(canonical_private_app_import, precheck)

    assert storage.calls == [
        "put_bytes",
        "put_dir_layered",
        "put_dir_layered",
        "put_dir_layered",
    ] + ["put_file"] * len(canonical_private_app_import.objects)
    assert [item.app_identity for item in uploaded.components] == [
        PRIVATE_SLUG,
        COMPONENT_SLUG,
    ]
    assert [item.layer_manifest_digest for item in uploaded.components] == [
        entry.record.component.layer_manifest_digest
        for entry in sorted(
            canonical_private_app_import.components,
            key=lambda value: value.record.identity,
        )
    ]


@pytest.mark.parametrize("receipt_kind", ["manifest", "task", "component", "object"])
async def test_wrong_upload_receipt_refuses_before_relational_write(
    publisher_factory: PublisherFactory,
    canonical_app_import: ValidatedDatasetImport,
    session: AsyncSession,
    reviewed_canonical_component: ReviewedComponent,
    receipt_kind: str,
) -> None:
    storage = WrongReceiptStorage(receipt_kind)
    publisher = publisher_factory(storage)
    precheck = await publisher.precheck(canonical_app_import)

    with pytest.raises(PublicationRefused) as caught:
        await publisher.upload(canonical_app_import, precheck)

    assert caught.value.code == "publication_conflict"
    assert caught.value.kind == "storage"
    assert await canonical_publication_count(session) == 0


async def test_storage_failure_propagates_with_zero_relational_publication(
    publisher_factory: PublisherFactory,
    canonical_app_import: ValidatedDatasetImport,
    session: AsyncSession,
    reviewed_canonical_component: ReviewedComponent,
) -> None:
    publisher = publisher_factory(FailingStorage(fail_on_call=2))
    precheck = await publisher.precheck(canonical_app_import)

    with pytest.raises(OSError, match="injected storage failure"):
        await publisher.upload(canonical_app_import, precheck)

    assert await canonical_publication_count(session) == 0


async def test_storage_timeout_inside_publish_propagates_as_a_retry_not_a_refusal(
    canonical_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    session: AsyncSession,
) -> None:
    timeout = requests.exceptions.ReadTimeout(
        "HTTPSConnectionPool(host='storage.googleapis.com', port=443): "
        "Read timed out. (read timeout=30.0)"
    )
    failing = publisher_factory(FailingStorage(fail_on_call=2, error=timeout))

    def importer(publisher: PostgresDatasetPublisher) -> HarborDatasetImporter:
        """The orchestrator's importer shape over one publisher."""
        return HarborDatasetImporter(
            principal=_admin(),
            reader=LocalManifestReader(),
            publisher=publisher,
            limits=ImportLimits(),
        )

    with pytest.raises(requests.exceptions.ReadTimeout):
        await importer(failing).import_harbor_dataset(
            ManifestLocation(canonical_fixture.root), canonical_fixture.manifest_digest
        )
    assert await import_attempt_rows(session, canonical_fixture.manifest_digest) == ()
    assert await canonical_publication_count(session) == 0

    retried = await importer(publisher_factory(valid_storage())).import_harbor_dataset(
        ManifestLocation(canonical_fixture.root), canonical_fixture.manifest_digest
    )
    assert retried.status == "accepted"


async def test_object_missing_from_storage_refuses_before_any_row(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    absent = canonical_import.manifest.objects[0].digest
    publisher = publisher_factory(ForgetfulStorage(absent))

    report = await publisher.publish(canonical_import)

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["publication_conflict"]
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0


async def test_sparse_membership_fails_inside_the_publication_transaction(
    publisher_factory: PublisherFactory,
    canonical_two_task_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """The deferred membership trigger must fire before `publish` returns.

    `validate_canonical_dataset_membership()` is `INITIALLY DEFERRED`, so
    nothing checks it until something forces it -- and a publisher that left
    that to whatever ends the transaction would hand its caller an `accepted`
    report for a publication Postgres was about to reject. One record's
    `ordinal` is moved off the dense sequence here, which is the smallest
    change that makes the set invalid while leaving every digest, path, and
    identity exactly as M1 validated them.
    """
    second = canonical_two_task_import.tasks[1]
    sparse = dataclasses.replace(
        canonical_two_task_import,
        tasks=(
            canonical_two_task_import.tasks[0],
            dataclasses.replace(
                second, record=second.record.model_copy(update={"ordinal": 5})
            ),
        ),
    )
    publisher = publisher_factory(valid_storage())

    with pytest.raises(sa.exc.IntegrityError):
        await publisher.publish(sparse)

    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0


async def test_legacy_suite_collision_refuses_before_any_upload(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """A legacy `datasets` row nothing canonical points at is still a conflict.

    `datasets` is unique on `(name, version, content_hash)` with NULLS NOT
    DISTINCT, and a classifier reading only `canonical_dataset_publications`
    cannot see that key at all -- so the first thing to learn about the
    collision would be the INSERT, two phases and a full upload too late.
    """
    await seed_legacy_dataset(session, canonical_import)
    storage = RecordingStorage(valid_storage())
    publisher = publisher_factory(storage)

    report = await publisher.publish(canonical_import)

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["identity_conflict"]
    assert storage.calls == []
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0


async def test_open_authoring_draft_refuses_instead_of_raising(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    users: dict[str, str],
) -> None:
    """`TaskIdentityInAuthoring` is a terminal state, not a crash.

    It is only reachable inside the publication transaction -- the draft is
    another writer's reservation of the same Harbor identity, and
    `index_prepared_bundle` is what checks it -- so the upload has already
    happened by the time it fires. Those bytes are content-addressed and
    harmless; what must not survive is a row.
    """
    await seed_open_new_task_draft(session, users["contributor"], canonical_import)
    storage = RecordingStorage(valid_storage())
    publisher = publisher_factory(storage)

    report = await publisher.publish(canonical_import)

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["task_identity_conflict"]
    assert storage.calls != []
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0


def test_publication_modules_import_without_source_adapter() -> None:
    """The guard the end-to-end test cannot make: module-level imports.

    `forbid_imports` around an already-imported module only sees lazy imports,
    so an adapter pulled in at the top of either module would sail past it.
    Dropping both from `sys.modules` and re-importing under the trap is what
    puts every module-level import back inside the trap's reach. The originals
    are restored afterwards so no later test binds to a second copy of these
    classes.
    """
    names = (
        "ge_api.services.harbor_dataset_import",
        "ge_api.services.harbor_dataset_publish",
    )
    saved = {name: sys.modules[name] for name in names if name in sys.modules}
    for name in names:
        sys.modules.pop(name, None)
    try:
        with forbid_imports({"git", "docker", "temporalio", "httpx"}):
            reimported = [importlib.import_module(name) for name in names]
    finally:
        sys.modules.update(saved)

    assert [module.__name__ for module in reimported] == list(names)
    assert callable(reimported[1].PostgresDatasetPublisher.publish)


# -- M2 terminal states -------------------------------------------------------
#
# Replay, identity conflict, post-upload failure, and cancellation. Each one
# asserts about what survived rather than about what was returned: a status is
# a claim, and the rows and the storage call log are the evidence for it.


#: Every table a publication writes a row into. Counted whole-table rather
#: than scoped to the import's own identity for the same reason
#: `imported_task_count` is: a rollback assertion restricted to the identity
#: under test would pass against a publisher that wrote the right rows under
#: the wrong one. The M3 half is spliced in from the support module's own
#: list rather than restated, so this census and `snapshot_private_rows`
#: cannot drift into covering different sets.
#:
#: **The rule**, pinned by `test_the_row_census_is_derived_from_the_schema`:
#: `canonical_dataset_publications` plus every table transitively reachable
#: from it by foreign key, plus the three rows a publication *creates but
#: does not own*:
#:
#: * `datasets` -- the legacy row whose primary key the publication shares,
#:   and therefore its parent rather than its child;
#: * `tasks` -- minted by `index_prepared_bundle`, which the membership only
#:   points at;
#: * `validity_gate_results` -- written by `_write_gate` on every indexed
#:   bundle, keyed on `tasks` rather than on anything canonical, so it hangs
#:   off a *sibling* of the publication and no downward closure can reach it.
#:
#: None of the three is a child of the publication, so each has to be named;
#: everything else is derived, which is why adding a table under the
#: publication and forgetting this line fails a test instead of quietly
#: shrinking every rollback proof in the file.
_PUBLICATION_ROW_TABLES: tuple[type[Any], ...] = (
    Dataset,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CanonicalDatasetComponent,
    TaskRow,
    ValidityGateResult,
    *PRIVATE_AGGREGATE_TABLES,
    ImportAttempt,
)


async def _row_totals(session: AsyncSession) -> dict[str, int]:
    """One count per table a publication can leave a row in, whoever wrote it.

    Compared as a *delta* rather than against zero because the claim is about
    what this operation left behind, and an absolute count quietly also
    asserts that the whole database started empty -- a much larger claim,
    owned by no test, and the one that broke when committed rows first
    appeared in this suite.

    The tables counted are whatever `_PUBLICATION_ROW_TABLES` holds, and that
    tuple is not complete by construction -- it is complete *by rule*, and the
    rule is the one stated beside it and enforced against `Base.metadata` by
    `test_the_row_census_is_derived_from_the_schema`: the publication's
    foreign-key closure plus the parent and siblings it writes but does not
    own. Saying so matters, because "every table a publication touches" is a
    claim no reading of this function can check and the pin is the only thing
    standing behind it.

    M2 counted two tables. M3's private app, its tools, its credentials, its
    component binding, and its durable attempt would all have survived a
    rollback proof that still counted only publications and tasks, and the
    same was already true of the membership, the component binding, the
    legacy `datasets` row, and the validity-gate row. `import_attempts` is in
    the census with the same meaning as the rest: on a path that *raised*,
    nothing is a terminal outcome and no receipt may exist either.
    """
    return {
        table.__tablename__: (
            await session.scalar(sa.select(sa.func.count()).select_from(table))
        )
        or 0
        for table in _PUBLICATION_ROW_TABLES
    }


class BlockingPublicationPublisher(PostgresDatasetPublisher):
    """The real publisher, parked inside its one publication transaction.

    Subclassed rather than monkeypatched so the barrier sits exactly where the
    claim is. Everything -- the indexed tasks, the legacy projection, the
    publication, its membership -- is written and flushed, the deferred
    triggers have already run, and nothing has committed. A caller cancelled
    at that point is the worst moment there is, and it must still leave no row.
    """

    def __init__(self, *, session: AsyncSession, admin_user_id: str) -> None:
        super().__init__(
            principal=admin_principal(admin_user_id),
            storage=valid_storage(),
            session_scope=session_scope_for(session),
            allow_legacy_unclassified=True,
        )
        self._session = session
        self.after_first_flush = asyncio.Event()
        self.release = asyncio.Event()
        #: What `transaction_open()` reports while the transaction is still
        #: open. Recorded so the reading taken during cleanup is known to be a
        #: distinction the probe can actually make, rather than a constant.
        self.open_at_flush = False

    async def _publish_locked(
        self,
        session: AsyncSession,
        validated: ValidatedDatasetImport,
        uploaded: UploadedDataset,
        precheck: PublicationPrecheck,
    ) -> UUID:
        dataset_id = await super()._publish_locked(
            session, validated, uploaded, precheck
        )
        self.open_at_flush = self.transaction_open()
        self.after_first_flush.set()
        await self.release.wait()
        return dataset_id

    async def committed_rows(self) -> int:
        """Publications visible on this publisher's own session.

        Read back through the session the cancelled transaction ran on, so a
        savepoint that was never rolled back would still be counted here. The
        caller compares two readings rather than one against zero.
        """
        return await canonical_publication_count(self._session)

    def transaction_open(self) -> bool:
        """Whether the publication transaction is still in progress.

        Sampled from inside the importer's cleanup, which is the only way to
        assert an *ordering* rather than an end state: rows that are absent
        afterwards are equally absent whether the rollback happened before the
        snapshots were removed or after.
        """
        return self._session.in_nested_transaction()


@pytest.fixture
def blocking_publisher(
    session: AsyncSession, users: dict[str, str]
) -> BlockingPublicationPublisher:
    return BlockingPublicationPublisher(session=session, admin_user_id=users["admin"])


@pytest.fixture
def blocking_importer(
    blocking_publisher: BlockingPublicationPublisher,
    snapshot_parent: Path,
    users: dict[str, str],
) -> HarborDatasetImporter:
    """The real M1 importer over a publisher that parks mid-transaction."""
    return HarborDatasetImporter(
        principal=admin_principal(users["admin"]),
        reader=LocalManifestReader(),
        publisher=blocking_publisher,
        limits=ImportLimits(),
        snapshot_parent=snapshot_parent,
    )


@pytest.fixture
def conflicting_canonical_location(tmp_path: Path) -> tuple[ManifestLocation, str]:
    fixture = write_redescribed_fixture(
        tmp_path / "dataset-conflict",
        "Reconverted from the same upstream revision by a later run.",
    )
    return ManifestLocation(root=fixture.root), fixture.manifest_digest


@pytest.fixture
async def accepted_identity(
    canonical_importer: HarborDatasetImporter,
    canonical_location: ManifestLocation,
    manifest_digest: str,
) -> DatasetIdentity:
    """One published dataset, so the next import has something to collide with."""
    report = await canonical_importer.import_harbor_dataset(
        canonical_location, manifest_digest
    )
    assert report.status == "accepted"
    assert report.dataset_identity is not None
    return report.dataset_identity


async def test_identical_manifest_replay_is_a_noop(
    canonical_importer: HarborDatasetImporter,
    canonical_location: ManifestLocation,
    manifest_digest: str,
    session: AsyncSession,
    recording_storage: RecordingStorage,
) -> None:
    """The second import of the same bytes writes nothing, anywhere.

    Not merely "returns duplicate": the rows are compared value by value,
    `created_at` included, and the storage call log is compared as a sequence.
    A publisher that re-uploaded every byte before discovering the duplicate
    would return the same status and fail here, which is the whole point --
    the short-circuit has to be in front of the upload, not behind it.
    """
    first = await canonical_importer.import_harbor_dataset(
        canonical_location, manifest_digest
    )
    before = await snapshot_publication_rows(session, first.dataset_identity)
    calls_before = tuple(recording_storage.calls)

    replay = await canonical_importer.import_harbor_dataset(
        canonical_location, manifest_digest
    )
    after = await snapshot_publication_rows(session, first.dataset_identity)

    assert first.status == "accepted"
    assert replay.status == "duplicate"
    assert replay.dataset_identity == first.dataset_identity
    assert replay.diagnostics == ()
    assert after == before
    assert tuple(recording_storage.calls) == calls_before
    assert calls_before != ()


async def test_identity_reuse_with_different_bytes_is_refused(
    canonical_importer: HarborDatasetImporter,
    conflicting_canonical_location: tuple[ManifestLocation, str],
    accepted_identity: DatasetIdentity,
    session: AsyncSession,
    recording_storage: RecordingStorage,
) -> None:
    """A second conversion of the same identity is refused before it uploads."""
    before = await snapshot_publication_rows(session, accepted_identity)
    calls_before = tuple(recording_storage.calls)

    report = await canonical_importer.import_harbor_dataset(
        conflicting_canonical_location[0], conflicting_canonical_location[1]
    )

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["identity_conflict"]
    assert report.manifest_digest == conflicting_canonical_location[1]
    assert await snapshot_publication_rows(session, accepted_identity) == before
    assert tuple(recording_storage.calls) == calls_before


async def test_post_upload_database_failure_leaves_zero_relational_publication(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database failure after a complete, verified upload publishes nothing.

    The injected failure fires *after* `_publish_locked` has written and
    flushed every row, which is the only place a partial publication could
    survive. What must be left is exactly the content-addressed bytes -- the
    ones a retry would write again at the same addresses -- and no row.
    """
    real_publish_locked = PostgresDatasetPublisher._publish_locked

    async def fail_after_membership_flush(
        publisher: PostgresDatasetPublisher,
        session: AsyncSession,
        validated: ValidatedDatasetImport,
        uploaded: UploadedDataset,
        precheck: PublicationPrecheck,
    ) -> None:
        await real_publish_locked(publisher, session, validated, uploaded, precheck)
        raise sa.exc.SQLAlchemyError("injected post-upload database failure")

    monkeypatch.setattr(
        PostgresDatasetPublisher, "_publish_locked", fail_after_membership_flush
    )
    storage = RecordingStorage(valid_storage())
    publisher = publisher_factory(storage)
    before = await _row_totals(session)

    with pytest.raises(
        sa.exc.SQLAlchemyError, match="injected post-upload database failure"
    ):
        await publisher.publish(canonical_import)

    assert storage.calls == ["put_bytes", "put_dir_layered", "put_file"]
    assert await storage.exists(canonical_import.manifest_digest)
    for record in canonical_import.manifest.objects:
        assert await storage.exists(record.digest)
    assert await _row_totals(session) == before


async def test_cancelled_upload_leaves_only_verified_cas_and_no_relational_rows(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """Cancellation mid-upload withholds a report and writes no row.

    The publisher must not convert cancellation into a terminal status: an
    import that was stopped is neither accepted nor duplicate nor refused, and
    reporting any of those would tell a caller something finished that did
    not. What is allowed to survive is CAS, and only bytes the store can still
    produce at the address it issued a receipt for.
    """
    storage = BlockingVerifiedStorage(block_on_call=2)
    publisher = publisher_factory(storage)
    before = await _row_totals(session)
    operation = asyncio.create_task(publisher.publish(canonical_import))
    # Bounded rather than bare: a publisher that stopped uploading before the
    # gated write should fail this test, not park the suite on it.
    await asyncio.wait_for(storage.blocked.wait(), timeout=30)

    operation.cancel()
    storage.release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation

    assert storage.unverified_objects == set()
    assert await storage.exists(canonical_import.manifest_digest)
    assert await _row_totals(session) == before


async def test_cancelled_publication_rolls_back_before_snapshot_cleanup(
    blocking_importer: HarborDatasetImporter,
    blocking_publisher: BlockingPublicationPublisher,
    snapshot_parent: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelled with every row flushed, the transaction still leaves none.

    The order is the claim, not just the end state: cleanup is sampled as it
    runs and the publication transaction is already closed by then. And the
    importer still owns that cleanup on the way out -- the mode-0700 snapshot
    root it created is gone by the time the `CancelledError` reaches the
    caller, because cancellation is not an excuse to leave extracted task
    bundles on disk.
    """
    module = harbor_dataset_module()
    original_rmtree = module.shutil.rmtree
    open_during_cleanup: list[bool] = []

    def observing_cleanup(*args: object, **kwargs: object) -> object:
        open_during_cleanup.append(blocking_publisher.transaction_open())
        return original_rmtree(*args, **kwargs)

    monkeypatch.setattr(module.shutil, "rmtree", observing_cleanup)
    before = await blocking_publisher.committed_rows()
    operation = asyncio.create_task(
        blocking_importer.import_harbor_dataset(
            ManifestLocation(root=DATASET_ROOT), MANIFEST_DIGEST
        )
    )
    while not blocking_publisher.after_first_flush.is_set() and not operation.done():
        await asyncio.sleep(0.001)
    assert blocking_publisher.after_first_flush.is_set()

    operation.cancel()
    blocking_publisher.release.set()

    with pytest.raises(asyncio.CancelledError):
        await operation

    assert blocking_publisher.open_at_flush is True
    assert open_during_cleanup == [False]
    assert await blocking_publisher.committed_rows() == before
    assert list(snapshot_parent.iterdir()) == []


async def test_snapshot_cleanup_failure_does_not_report_accepted(
    canonical_importer: HarborDatasetImporter,
    canonical_location: ManifestLocation,
    manifest_digest: str,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publication that succeeded and a cleanup that failed is not accepted.

    Cleanup is the importer's, on every path (task 3), and it is fail-closed:
    snapshots the importer cannot remove are extracted bundles left in a
    temporary directory, and swallowing that to hand back the `accepted`
    report the publisher earned would hide it behind a success.
    """
    module = harbor_dataset_module()

    def refused_cleanup(*args: object, **kwargs: object) -> None:
        assert kwargs.get("ignore_errors") is not True
        raise OSError("cleanup refused")

    monkeypatch.setattr(module.shutil, "rmtree", refused_cleanup)
    before = await canonical_publication_count(session)

    with pytest.raises(OSError, match="cleanup refused"):
        await canonical_importer.import_harbor_dataset(
            canonical_location, manifest_digest
        )

    monkeypatch.undo()
    assert await canonical_publication_count(session) == before + 1


async def test_both_lock_phases_bound_their_wait_at_thirty_seconds(
    publisher: PostgresDatasetPublisher,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    """Both transactions that take the publication's locks bound the wait.

    `test_publication_lock_timeout_escapes_publish_unconverted` proves a
    timeout is emitted at all, but it proves it about a rewritten value -- the
    production literal is exactly what that fixture replaces. So the literal
    is asserted here instead, and once per phase: the preflight takes the same
    dataset, legacy, task, and component keys as the publication transaction,
    and an unbounded wait there is an operator staring at a `ge-ingest
    dataset` that has printed nothing and may never return.
    """
    statements: list[str] = []
    execute = session.execute

    async def recording(statement: object, *args: object, **kwargs: object):
        statements.append(str(statement))
        return await execute(statement, *args, **kwargs)  # type: ignore[arg-type]

    session.execute = recording  # type: ignore[method-assign, assignment]
    try:
        report = await publisher.publish(canonical_import)
    finally:
        session.execute = execute  # type: ignore[method-assign]

    assert report.status == "accepted"
    assert [item for item in statements if "lock_timeout" in item] == [
        "SET LOCAL lock_timeout = '30s'",
        "SET LOCAL lock_timeout = '30s'",
    ]


# -- M3: every M2 invariant, re-proved with a private app in the dataset ------
#
# Each of these passed on the merged M2 base against a reviewed-only dataset.
# They are re-asserted over a dataset that also registers a private app,
# because that is the case M3 introduced and the one where a regression would
# hide: the publication now writes four more tables and one durable receipt,
# and "nothing survived" is a different claim once there is more to survive.

#: The three lock keys the base fixture's identity produces, spelled the way
#: `_lock_publication_identities` spells them. Literals rather than values
#: re-derived from the manifest: a test that rebuilt the key with the same
#: expression production uses would agree with a publisher that changed both.
DATASET_IDENTITY = (
    "fixture/ticket116-minimal:1.0.0:sha256:"
    "38e55cd12418088f565b565776363c05646a8c8662590f1c3f507b947c53b5ea"
)
LEGACY_IDENTITY = (
    "fixture/ticket116-minimal:1.0.0:sha256:"
    "eb4e4b11b0298c8ce9a67d7b8afb5f8e47a027b72975494f16eafe603543e9eb"
)
TASK_IDENTITY = "fixture/minimal-no-app"


def _tables_referencing(target: str) -> set[str]:
    """Every mapped table carrying a foreign key into `target`."""
    return {
        table.name
        for table in Base.metadata.tables.values()
        if any(key.column.table.name == target for key in table.foreign_keys)
    }


def _transitively_under(root: str) -> set[str]:
    """`root` and everything reachable from it by following foreign keys down.

    A closure rather than one hop: `dataset_private_app_tools` references the
    private app, which references the publication, so a single-hop rule would
    miss exactly the tables M3 added.
    """
    reached = {root}
    frontier = [root]
    while frontier:
        for child in _tables_referencing(frontier.pop()) - reached:
            reached.add(child)
            frontier.append(child)
    return reached


def test_the_row_census_is_derived_from_the_schema() -> None:
    """Pin the hand-written census table lists against schema metadata."""
    assert {table.__tablename__ for table in PRIVATE_AGGREGATE_TABLES} == (
        _transitively_under("dataset_private_apps")
    )

    # Publication-created rows outside its downward foreign-key closure.
    created_but_not_owned = {"datasets", "tasks", "validity_gate_results"}
    # Control-plane consumers point at publications but remain independently owned.
    external_consumers = {
        "cli_job_imports",
        "completed_rounds",
        "analyses",
        "analysis_files",
        "analysis_jobs",
        "analysis_sources",
        "analysis_trials",
        "skill_refinements",
        "skill_activations",
        "dataset_pipeline_runs",
        "analyze_dataset_judge_stats",
        "analyze_dataset_stats",
        "leaderboard_groups",
        "run_groups",
        "run_group_additional_grading_requests",
        "run_group_attempt_current_executions",
        "run_group_attempt_executions",
        "run_group_attempt_initial_jobs",
        "run_group_attempt_retry_requests",
        "run_group_attempt_slots",
        "run_group_env",
        "run_group_jobs",
        "run_group_operator_retry_reasons",
        "run_group_operator_retry_requests",
        "run_group_placement_decisions",
        "run_group_sample_ordinals",
        "run_group_targets",
        "run_group_tasks",
        "run_group_task_revisions",
    }
    assert {table.__tablename__ for table in _PUBLICATION_ROW_TABLES} == (
        (_transitively_under("canonical_dataset_publications") - external_consumers)
        | created_but_not_owned
    )

    # Every private aggregate row must be included in the publication census.
    assert {table.__tablename__ for table in PRIVATE_AGGREGATE_TABLES} <= (
        {table.__tablename__ for table in _PUBLICATION_ROW_TABLES}
    )


async def test_private_replay_changes_no_publication_row(
    canonical_private_app_importer: HarborDatasetImporter,
    private_location: ManifestLocation,
    private_manifest_digest: str,
    session: AsyncSession,
    recording_storage: RecordingStorage,
) -> None:
    """The second import of a two-app dataset writes nothing, anywhere.

    M2 proved this over the publication tables. The private aggregate is
    compared the same way and for the same reason -- values and `created_at`
    included, so a publisher that deleted and rewrote the same logical rows
    fails here rather than passing on a status -- and the storage call log is
    compared as a sequence, because the duplicate short-circuit has to sit in
    front of the upload rather than behind it.
    """
    first = await canonical_private_app_importer.import_harbor_dataset(
        private_location, private_manifest_digest
    )
    before = await snapshot_publication_rows(session, first.dataset_identity)
    private_before = await snapshot_private_rows(session, first.dataset_identity)
    calls_before = tuple(recording_storage.calls)

    replay = await canonical_private_app_importer.import_harbor_dataset(
        private_location, private_manifest_digest
    )

    assert [first.status, replay.status] == ["accepted", "duplicate"]
    assert first.private_app_total == 1
    assert replay.private_app_total == 1
    assert replay.dataset_identity == first.dataset_identity
    assert replay.diagnostics == ()
    assert await snapshot_publication_rows(session, first.dataset_identity) == before
    assert (
        await snapshot_private_rows(session, first.dataset_identity) == private_before
    )
    assert tuple(recording_storage.calls) == calls_before
    assert calls_before != ()


async def test_private_publication_rolls_back_whole_on_late_failure(
    publisher_factory: PublisherFactory,
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after the private rows are flushed leaves none of them.

    The injection fires inside `_write_private_apps`, after its own flush, so
    every private row exists in the transaction at the moment it raises. What
    must be left is nothing: not the publication, not the indexed task, not
    the private app -- and not a receipt, because an import that raised is a
    retry rather than a terminal outcome.
    """
    real_write = publisher_module._write_private_apps

    async def fail_after_private_flush(*args: object, **kwargs: object) -> None:
        await real_write(*args, **kwargs)  # type: ignore[arg-type]
        raise sa.exc.SQLAlchemyError("injected private-app failure")

    monkeypatch.setattr(
        publisher_module, "_write_private_apps", fail_after_private_flush
    )
    publisher = publisher_factory(valid_storage())

    with pytest.raises(sa.exc.SQLAlchemyError, match="injected private-app failure"):
        await publisher.publish(canonical_private_app_import)

    assert await canonical_publication_count(session) == 0
    assert await private_app_count(session) == 0
    assert await imported_task_count(session) == 0
    assert (
        await import_attempt_rows(session, canonical_private_app_import.manifest_digest)
        == ()
    )


async def test_private_import_cleans_up_its_snapshots(
    canonical_private_app_importer: HarborDatasetImporter,
    private_location: ManifestLocation,
    private_manifest_digest: str,
    snapshot_parent: Path,
) -> None:
    """M2's importer-owned cleanup, over a two-component dataset.

    Two component trees are extracted rather than one, and the private one is
    the tree no reviewed component ever claimed -- so a cleanup that walked
    the resolved bindings instead of the snapshot root would leave exactly it
    behind.
    """
    report = await canonical_private_app_importer.import_harbor_dataset(
        private_location, private_manifest_digest
    )

    assert report.status == "accepted"
    assert list(snapshot_parent.iterdir()) == []


async def test_lock_order_is_unchanged_by_private_apps(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
    lock_recorder: LockRecorder,
) -> None:
    """Private identities take the same component lock reviewed ones take.

    No new key is introduced. `_lock_publication_identities` locks every
    entry in `validated.components`, and that has always been every manifest
    app -- so the deterministic order M2 established still holds with a
    private app in the set, and there is no second ordering to interleave
    with it. Proved by reading the keys rather than by argument, because "we
    added no lock" is exactly the kind of claim that stays true in the prose
    after it has stopped being true in the code.
    """
    publisher = publisher_for_session(session, users["admin"])

    await publisher.precheck(canonical_private_app_import)

    assert lock_recorder.keys == [
        f"ge:dataset:{DATASET_IDENTITY}",
        f"ge:legacy-dataset:{LEGACY_IDENTITY}",
        f"ge:task:{TASK_IDENTITY}",
        f"ge:component:{PRIVATE_SLUG}",
        f"ge:component:{COMPONENT_SLUG}",
    ]


async def test_private_post_upload_failure_leaves_no_row_in_any_table(
    publisher_factory: PublisherFactory,
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2's post-upload rollback, now counted over all seven tables.

    The injected failure fires after `_publish_locked` has written and
    flushed everything -- the indexed task, the legacy projection, the
    publication, both component bindings, the private app and its children --
    which is the only place a partial publication could survive. What is
    allowed to remain is the content-addressed bytes a retry would write
    again at the same addresses, and no row in any table at all.
    """
    real_publish_locked = PostgresDatasetPublisher._publish_locked

    async def fail_after_private_flush(
        publisher: PostgresDatasetPublisher,
        session: AsyncSession,
        validated: ValidatedDatasetImport,
        uploaded: UploadedDataset,
        precheck: PublicationPrecheck,
    ) -> None:
        await real_publish_locked(publisher, session, validated, uploaded, precheck)
        raise sa.exc.SQLAlchemyError("injected two-app database failure")

    monkeypatch.setattr(
        PostgresDatasetPublisher, "_publish_locked", fail_after_private_flush
    )
    storage = RecordingStorage(valid_storage())
    publisher = publisher_factory(storage)
    before = await _row_totals(session)

    with pytest.raises(
        sa.exc.SQLAlchemyError, match="injected two-app database failure"
    ):
        await publisher.publish(canonical_private_app_import)

    # The manifest, the task bundle, both component trees, and the two
    # standalone objects -- the two-app dataset's whole upload, in the fixed
    # order `upload` documents.
    assert storage.calls == [
        "put_bytes",
        "put_dir_layered",
        "put_dir_layered",
        "put_dir_layered",
        "put_file",
        "put_file",
    ]
    assert await storage.exists(canonical_private_app_import.manifest_digest)
    for record in canonical_private_app_import.manifest.objects:
        assert await storage.exists(record.digest)
    assert await _row_totals(session) == before


async def test_cancelled_private_publication_leaves_no_row_in_any_table(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """Cancelled with every private row flushed, the transaction leaves none.

    The rows are asserted *present* while the publisher is parked, which is
    what stops this passing vacuously: a publisher that never wrote a private
    app would satisfy the after-count on its own. Then the caller is
    cancelled at the worst moment there is -- everything written, the
    deferred triggers already run, nothing committed -- and every table has
    to come back to where it started, receipt included.
    """
    publisher = BlockingPublicationPublisher(
        session=session, admin_user_id=users["admin"]
    )
    before = await _row_totals(session)
    operation = asyncio.create_task(publisher.publish(canonical_private_app_import))
    # Read while parked, released in a `finally`: a wrong reading here must
    # fail the test, not park the suite behind a publisher still waiting on
    # an event nobody is left to set.
    try:
        await asyncio.wait_for(publisher.after_first_flush.wait(), timeout=30)
        parked = await _row_totals(session)
    finally:
        operation.cancel()
        publisher.release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation

    assert parked["dataset_private_apps"] == before["dataset_private_apps"] + 1
    assert parked["dataset_private_app_tools"] == (
        before["dataset_private_app_tools"] + 2
    )
    assert parked["dataset_private_app_credentials"] == (
        before["dataset_private_app_credentials"] + 2
    )
    assert parked["canonical_dataset_private_components"] == (
        before["canonical_dataset_private_components"] + 1
    )
    # The one census entry no closure can derive, observed rather than
    # assumed: `_write_gate` runs per indexed bundle, this fixture has one
    # task, and the row is inside the publication transaction like the rest.
    assert parked["validity_gate_results"] == before["validity_gate_results"] + 1
    assert await _row_totals(session) == before


class ReattestingPublisher(PostgresDatasetPublisher):
    """The real publisher, with a reviewed component landing mid-flight.

    The catalog row is inserted between the preflight and the publication
    transaction -- inside `upload`, which is exactly the window `publish`
    documents its re-classification as covering. Subclassed rather than
    monkeypatched so the interleaving sits at the phase boundary the claim is
    about rather than wherever a patch happened to bite.

    **The approval is written on the suite's own session, not on an
    independent connection**, so this models a reviewer whose work is already
    visible to this transaction rather than one racing it on another backend.
    That is the weaker of the two readings and the right one here: the claim
    under test is that the publication transaction *re-asks* the catalog, and
    an answer it could not yet see would prove nothing about whether it asked.
    Contention between two real backends is `test_z_harbor_dataset_
    concurrency.py`'s job and is proved there against committed rows.
    """

    def __init__(
        self,
        *,
        session: AsyncSession,
        admin_user_id: str,
        record: AppRecord,
        digest: str,
    ) -> None:
        super().__init__(
            principal=admin_principal(admin_user_id),
            storage=valid_storage(),
            session_scope=session_scope_for(session),
            allow_legacy_unclassified=True,
        )
        self._session = session
        self._admin_user_id = admin_user_id
        self._record = record
        self._digest = digest
        #: What the preflight decided, kept so the test can prove the
        #: interleaving was real: a run whose preflight had already seen the
        #: reviewed component never exercised the re-classification at all.
        self.planned_private: tuple[str, ...] = ()

    async def upload(
        self,
        validated: ValidatedDatasetImport,
        precheck: PublicationPrecheck,
    ) -> UploadedDataset:
        uploaded = await super().upload(validated, precheck)
        self.planned_private = tuple(
            plan.record.identity for plan in precheck.private_apps
        )
        await insert_reviewed_component(
            self._session,
            self._admin_user_id,
            self._record,
            app_state=SecurityReviewState.APPROVED,
            component_state=SecurityReviewState.APPROVED,
            digest=self._digest,
        )
        return uploaded


async def test_reviewed_approval_between_precheck_and_publication_is_never_private(
    session: AsyncSession,
    users: dict[str, str],
    canonical_private_app_import: ValidatedDatasetImport,
    reviewed_private_fixture_catalog: None,
) -> None:
    """A slug the catalog takes mid-import stops being private, immediately.

    The dangerous shape is the one where the preflight plans a private
    registration, a reviewer approves that very slug while the bytes upload,
    and the publication writes the plan it was handed -- an import routing
    around a security review by winning a race. The publication transaction
    re-classifies under its own locks, so the app comes back as the reviewed
    binding or as the conflict its state deserves; here the approved
    component carries a digest this manifest never declared, which is
    `reviewed_component_conflict`.

    What must not happen is a private row, and the refusal is durable: the
    receipt is the only record an operator has of an import that ended
    without publishing.
    """
    record = next(
        item.record
        for item in canonical_private_app_import.components
        if item.record.slug == PRIVATE_SLUG
    )
    publisher = ReattestingPublisher(
        session=session,
        admin_user_id=users["admin"],
        record=record,
        digest=digest_bytes(b"a component tree the reviewer approved instead"),
    )

    report = await publisher.publish(canonical_private_app_import)

    assert publisher.planned_private == (PRIVATE_SLUG,)
    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["reviewed_component_conflict"]
    assert await private_app_count(session) == 0
    assert await canonical_publication_count(session) == 0
    attempts = await import_attempt_rows(
        session, canonical_private_app_import.manifest_digest
    )
    assert [attempt.status for attempt in attempts] == ["refused"]
