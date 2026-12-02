"""Compare sparse and full publication using canonical manifests and Postgres."""

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import BinaryIO
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from dataset_predecessor_support import _new_run
from harbor_dataset_test_support import (
    CanonicalFixture,
    PublisherFactory,
    admin_principal,
    read_canonical_projection,
    session_scope_for,
    validated_import,
    write_n_task_fixture,
    write_private_app_fixture,
)
from harbor_dataset_test_support import publisher_factory as publisher_factory
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from harbor_dataset_publish_statements_support import _accepted_report

from ge_api.db.tables import CanonicalDatasetPublication
from ge_api.db.tables.canonical_datasets import DatasetCasGenerationProof
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.dataset_cas_generation_proofs import verify_carried_generations
from ge_api.services.harbor_dataset_curate import write_manifest, write_object
from ge_api.services.harbor_dataset_import import (
    MANIFEST_NAME,
    DatasetPublisher,
    DatasetReusePlan,
    HarborDatasetImporter,
    HarborDatasetManifestV1,
    ImportLimits,
    ImportReport,
    LocalManifestReader,
    ManifestLocation,
    verify_stored_manifest,
)
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    read_import_attempts,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    tree_entries,
    tree_resources,
)
from ge_core.ports.storage import StoredObject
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


class _MeasuredStorage(LocalFileStorage):
    """Track payloads handed to CAS before the real local writes."""

    def __init__(self, root: Path) -> None:
        """Use a private CAS for each comparison."""
        super().__init__(root)
        self.put_digests: list[str] = []

    async def put_file(
        self, source: Path, *, expected_digest: str, content_type: str | None = None
    ) -> StoredObject:
        """Record exactly which verified payload the publisher passes in."""
        self.put_digests.append(expected_digest)
        return await super().put_file(
            source, expected_digest=expected_digest, content_type=content_type
        )


class _VersionedStorage(_MeasuredStorage):
    """Use local bytes with the immutable-generation contract of Cloud Storage."""

    generation_namespace = "gcs://isolated-fixture/sha256"

    def __init__(self, root: Path) -> None:
        """Track media opens and explicit replacements in one CAS directory."""
        super().__init__(root)
        self.generations: dict[str, int] = {}
        self.generation_reads: list[tuple[str, int]] = []

    async def object_generations(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, int] | None:
        """Return the live generation of each existing, correctly sized object."""
        try:
            for digest, size in expected_sizes.items():
                if await self.stat(digest) != size:
                    return None
        except FileNotFoundError:
            return None
        return {digest: self.generations.get(digest, 1) for digest in expected_sizes}

    def open_generation_reader(
        self, digest: str, *, expected_size: int, generation: int
    ) -> BinaryIO:
        """Record and open the requested generation."""
        assert generation == self.generations.get(digest, 1)
        self.generation_reads.append((digest, expected_size))
        return self.open_reader(digest, expected_size=expected_size)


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




