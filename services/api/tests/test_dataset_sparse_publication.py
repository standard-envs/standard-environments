"""Compare sparse and full publication using canonical manifests and Postgres."""

import json
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from harbor_dataset_test_support import (
    CanonicalFixture,
    admin_principal,
    write_n_task_fixture,
    write_private_app_fixture,
)

from ge_api.services.bundles import harbor_content_digest
from ge_api.services.harbor_dataset_curate import write_manifest, write_object
from ge_api.services.harbor_dataset_import import (
    MANIFEST_NAME,
    DatasetPublisher,
    DatasetReusePlan,
    HarborDatasetImporter,
    ImportLimits,
    ImportReport,
    LocalManifestReader,
    ManifestLocation,
    verify_stored_manifest,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    encode_layer_manifest,
    tree_entries,
    tree_resources,
)
from ge_orchestrator.dataset_predecessor import PredecessorCheckingPublisher

_CARRIED = b"shared artifact\n" * 131_072


def _object_path(root: Path, digest: str) -> Path:
    """Find the canonical envelope path of a digest."""
    hex_digest = digest.removeprefix("sha256:")
    return root / "objects" / "sha256" / hex_digest[:2] / hex_digest[2:4] / hex_digest


def _version(
    root: Path, version: str, *, change_bytes: bool = False, mode: bool = False
) -> tuple[CanonicalFixture, set[str]]:
    """Create two tasks sharing a 2 MiB blob, with one optional task edit."""
    write_n_task_fixture(root, 2)
    document = json.loads((root / MANIFEST_NAME).read_bytes())
    document["dataset"]["version"] = version
    objects = {item["digest"]: item for item in document["objects"]}

    def add(data: bytes, kind: str, content_type: str | None = None) -> str:
        """Store a fixture object and declare its exact inventory entry."""
        digest = write_object(root, data)
        objects[digest] = dict(
            digest=digest, kind=kind, content_type=content_type, size_bytes=len(data)
        )
        return digest

    add(_CARRIED, "blob")
    expected_new: set[str] = set()
    for task in document["tasks"]:
        bundle = root / task["bundle_path"]
        (bundle / "tests/carried.bin").write_bytes(_CARRIED)
        if task["ordinal"] == 0:
            if change_bytes:
                instruction = bundle / "instruction.md"
                data = instruction.read_bytes() + b"\n"
                instruction.write_bytes(data)
                expected_new.add(add(data, "blob"))
            if mode:
                script = bundle / "tests/test.sh"
                script.chmod(0o644 if script.stat().st_mode & 0o111 else 0o755)
        entries = tree_entries(bundle)
        del objects[task["bundle_manifest_digest"]]
        layer_digest = add(
            encode_layer_manifest(entries), "layered_manifest", CONTENT_TYPE
        )
        if task["ordinal"] == 0 and (change_bytes or mode):
            expected_new.add(layer_digest)
        task.update(
            bundle_digest=harbor_content_digest(bundle),
            bundle_manifest_digest=layer_digest,
            resources=tree_resources(entries),
        )
    document["objects"] = [objects[digest] for digest in sorted(objects)]
    return CanonicalFixture(root, write_manifest(root, document)), expected_new


async def _publish(
    fixture: CanonicalFixture,
    publisher: DatasetPublisher,
    reader: LocalManifestReader,
    *,
    sparse: bool = False,
    taxonomy: bool = False,
) -> ImportReport:
    """Run the real importer over a local envelope and optional pin."""
    prepare_reuse = None
    if sparse:
        assert isinstance(publisher, PredecessorCheckingPublisher)
        prepare_reuse = partial(publisher.prepare_reuse, taxonomy_required=taxonomy)
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=reader,
        publisher=publisher,
        limits=ImportLimits(),
        prepare_reuse=prepare_reuse,
    )
    return await importer.import_harbor_dataset(
        ManifestLocation(fixture.root), fixture.manifest_digest
    )


async def test_dry_run_does_not_resolve_a_predecessor(tmp_path: Path) -> None:
    """Dry runs still check their whole local envelope."""
    fixture, _ = _version(tmp_path / "target", "1.0.1")
    resolver = Mock(side_effect=AssertionError("dry run resolved a predecessor"))
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=Mock(),
        limits=ImportLimits(),
        prepare_reuse=resolver,
    )
    report = await importer.import_harbor_dataset(
        ManifestLocation(fixture.root), fixture.manifest_digest, dry_run=True
    )
    assert report.status == "dry_run_valid"
    resolver.assert_not_called()


async def test_sparse_import_refuses_apps_even_with_a_predecessor(
    tmp_path: Path,
) -> None:
    """The import boundary refuses apps if an injected resolver permits sparse reuse."""
    base, _ = _version(tmp_path / "base", "1.0.0")
    target = write_private_app_fixture(tmp_path / "target")
    storage = LocalFileStorage(tmp_path / "cas")
    limits = ImportLimits()
    predecessor = verify_stored_manifest(
        (base.root / MANIFEST_NAME).read_bytes(), base.manifest_digest, limits
    )
    for record in predecessor.objects:
        await storage.put_bytes(_object_path(base.root, record.digest).read_bytes())
    publisher = Mock(spec=DatasetPublisher)
    publisher.publish = AsyncMock(return_value=Mock(status="accepted"))
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=limits,
        prepare_reuse=AsyncMock(
            return_value=DatasetReusePlan(predecessor, storage, publisher)
        ),
    )

    report = await importer.import_harbor_dataset(
        ManifestLocation(target.root), target.manifest_digest
    )

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["sparse_apps_unsupported"]
    publisher.publish.assert_not_awaited()


async def test_recover_without_snapshotting_already_stored_files(
    tmp_path: Path,
) -> None:
    """The retained envelope has only the one object whose upload was outstanding."""
    fixture, _ = _version(tmp_path / "target", "1.0.1")
    manifest = verify_stored_manifest(
        (fixture.root / MANIFEST_NAME).read_bytes(),
        fixture.manifest_digest,
        ImportLimits(),
    )
    storage = LocalFileStorage(tmp_path / "cas")
    missing = next(
        record.digest
        for record in manifest.objects
        if record.kind == "layered_manifest"
    )
    available = set()
    for record in manifest.objects:
        if record.digest != missing:
            source = _object_path(fixture.root, record.digest)
            await storage.put_bytes(source.read_bytes())
            source.unlink()
            available.add(record.digest)
    publisher = Mock(spec=DatasetPublisher)
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=ImportLimits(),
        prepare_reuse=AsyncMock(
            return_value=DatasetReusePlan(
                None, storage, publisher, confirmed=frozenset(available)
            )
        ),
    )
    await importer.import_harbor_dataset(
        ManifestLocation(fixture.root), fixture.manifest_digest
    )
    validated = publisher.publish.await_args.args[0]
    assert validated.sparse
    assert [item.record.digest for item in validated.objects] == [missing]
    assert validated.carried_digests == available


@pytest.mark.parametrize("case", ["full", "sparse", "component", "component-retry"])
async def test_streaming_uses_bounded_copies_and_preserves_layers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Keep layer IDs stable and send each blob once."""
    from contextlib import nullcontext
    from uuid import uuid4

    from ge_api.services.dataset_upload_inventory import UploadInventory
    from ge_api.services.harbor_dataset_publish import (
        PostgresDatasetPublisher,
        PublicationPrecheck,
    )
    from ge_core.layer_manifest import digest_bytes
    from ge_core.ports.storage import InventoryStorage, StoredObject

    fixture = (
        write_private_app_fixture(tmp_path / "target")
        if case.startswith("component")
        else _version(tmp_path / "target", "1.0.1")[0]
    )
    manifest = verify_stored_manifest(
        (fixture.root / MANIFEST_NAME).read_bytes(),
        fixture.manifest_digest,
        ImportLimits(),
    )
    confirmed = frozenset(
        item.digest
        for item in manifest.objects
        if item.kind == "blob" and case in {"sparse", "component-retry"}
    )
    store = Mock(
        spec=InventoryStorage,
        upload_concurrency=2,
        upload_attempts=4,
        single_attempt=nullcontext,
    )
    cas = LocalFileStorage(tmp_path / "cas")
    for digest in confirmed:
        await cas.put_bytes(_object_path(fixture.root, digest).read_bytes())
    store.read_range = cas.read_range
    store.open_reader = cas.open_reader
    store.is_transient.return_value = False
    sent = []
    paths = []

    async def put_file(path, *, expected_digest, content_type):
        """Observe the staged body before the worker deletes its private copy."""
        assert len(list(path.parent.iterdir())) <= 2
        data = path.read_bytes()
        assert digest_bytes(data) == expected_digest
        paths.append(path)
        sent.append(expected_digest)
        return StoredObject(
            digest=expected_digest, size_bytes=len(data), content_type=content_type
        )

    store.put_file = put_file
    store.put_bytes = AsyncMock(
        return_value=StoredObject(
            digest=fixture.manifest_digest,
            size_bytes=(fixture.root / MANIFEST_NAME).stat().st_size,
        )
    )
    monkeypatch.setattr(
        UploadInventory, "claim", AsyncMock(side_effect=lambda keys, token: set(keys))
    )
    monkeypatch.setattr(UploadInventory, "settle", AsyncMock())
    pg = PostgresDatasetPublisher(
        principal=admin_principal(),
        storage=store,
        session_scope=Mock(),
        run_id=uuid4(),
        allow_legacy_unclassified=True,
    )
    results = []

    async def publish(validated):
        """Exercise the real publisher transfer without opening a database."""
        assert validated.source is not None
        assert not list(validated.source.scratch.iterdir())
        result = await pg.upload(
            validated, PublicationPrecheck(duplicate=False, components=())
        )
        assert not any(path.exists() for path in paths)
        results.append(result)
        return Mock(status="accepted")

    sink = Mock(publish=publish)
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=sink,
        limits=ImportLimits(),
        prepare_reuse=AsyncMock(
            return_value=DatasetReusePlan(
                None, store, sink, confirmed=confirmed, stream=True
            )
        ),
    )
    report = await importer.import_harbor_dataset(
        ManifestLocation(fixture.root), fixture.manifest_digest
    )
    assert report.status == "accepted", report
    (result,) = results
    expected = sorted(
        item.digest for item in manifest.objects if item.digest not in confirmed
    )
    assert sorted(sent) == expected
    assert [receipt.digest for receipt in result.objects] == expected
    assert [task.archive_digest for task in result.tasks] == [
        task.bundle_manifest_digest for task in manifest.tasks
    ]
    assert [app.layer_manifest_digest for app in result.components] == [
        app.component.layer_manifest_digest for app in manifest.apps
    ]
