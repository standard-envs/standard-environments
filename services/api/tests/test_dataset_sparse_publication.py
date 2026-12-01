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
from test_harbor_dataset_publish_statements import _accepted_report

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


async def test_sparse_import_matches_full_and_replay_checks_carried_payloads(
    session: AsyncSession,
    users: dict[str, str],
    publisher_factory: PublisherFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Require identical manifest, ordered membership, and taxonomy evidence."""
    base, _ = _version(tmp_path / "base", "1.0.0")
    target, new = _version(tmp_path / "target", "1.0.1", change_bytes=True, mode=True)
    taxonomy_report = _accepted_report(
        await validated_import(target, tmp_path / "report")
    )
    outcomes = []
    for sparse in (False, True):
        savepoint = await session.begin_nested()
        storage = _MeasuredStorage(tmp_path / f"cas-{sparse}")
        assert (
            await _publish(base, publisher_factory(storage), LocalManifestReader())
        ).status == "accepted"
        run = await _new_run(session, users["admin"], target.manifest_digest)
        scope = session_scope_for(session)
        publisher = PostgresDatasetPublisher(
            principal=admin_principal(),
            storage=storage,
            session_scope=scope,
            taxonomy_report=taxonomy_report,
            taxonomy_report_digest="sha256:" + "c" * 64,
        )
        wrapper = PredecessorCheckingPublisher(
            publisher, scope, storage, ImportLimits(), run
        )
        reader = LocalManifestReader()
        storage.put_digests.clear()
        copy = Mock(wraps=reader.snapshot_object)
        if sparse:
            monkeypatch.setattr(reader, "snapshot_object", copy)
            monkeypatch.setattr(
                reader,
                "snapshot_tree",
                Mock(side_effect=AssertionError("walked a task tree")),
            )
            monkeypatch.setattr(
                reader,
                "read_object",
                Mock(side_effect=AssertionError("ran the full hash pass")),
            )
            _object_path(target.root, digest_bytes(_CARRIED)).unlink()
            for task_dir in (target.root / "tasks").iterdir():
                (task_dir / "tests/carried.bin").unlink()

        report = await _publish(target, wrapper, reader, sparse=sparse, taxonomy=True)
        assert report.status == "accepted", report
        projection = await read_canonical_projection(
            session, report.dataset_identity, storage
        )
        outcomes.append(
            (
                await storage.get_bytes(target.manifest_digest),
                [
                    (
                        row.ordinal,
                        row.harbor_name,
                        row.task_digest,
                        row.bundle_manifest_digest,
                    )
                    for row in projection.tasks
                ],
            )
        )
        if sparse:
            assert sorted(
                call.args[1].digest for call in copy.call_args_list
            ) == sorted(new)
            assert sorted(storage.put_digests) == sorted(new)
            entries = decode_layer_manifest(
                await storage.get_bytes(projection.tasks[0].bundle_manifest_digest)
            )
            mode = next(
                entry.mode for entry in entries if entry.path == "tests/test.sh"
            )
            source_mode = (
                (target.root / "tasks/minimal-no-app/tests/test.sh").stat().st_mode
            )
            assert mode == (0o755 if source_mode & 0o111 else 0o644)

            await session.refresh(run)
            assert run.reuse_base_decided
            assert run.reuse_base_manifest_digest == base.manifest_digest
            replay = PredecessorCheckingPublisher(
                publisher, scope, storage, ImportLimits(), run, replay=True
            )
            storage.put_digests.clear()
            with monkeypatch.context() as during_replay:
                put_manifest = Mock(wraps=storage.put_bytes)
                during_replay.setattr(storage, "put_bytes", put_manifest)
                assert (
                    await _publish(target, replay, reader, sparse=True, taxonomy=True)
                ).status == "duplicate"
                put_manifest.assert_not_called()
            assert not storage.put_digests
            await storage.delete(digest_bytes(_CARRIED))
            refused = await _publish(target, replay, reader, sparse=True, taxonomy=True)
            assert [item.code for item in refused.diagnostics] == [
                "publication_conflict"
            ]
        await savepoint.rollback()

    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] == (target.root / MANIFEST_NAME).read_bytes()


async def test_sparse_publication_reuses_only_proven_live_generations(
    session: AsyncSession,
    users: dict[str, str],
    publisher_factory: PublisherFactory,
    tmp_path: Path,
) -> None:
    """Cold publication verifies a shared body once. Warm replay uses the proof."""
    base, _ = _version(tmp_path / "base", "1.0.0")
    target, new = _version(tmp_path / "target", "1.0.1", change_bytes=True)
    storage = _VersionedStorage(tmp_path / "cas")
    publisher = publisher_factory(storage)
    reader = LocalManifestReader()
    assert (await _publish(base, publisher, reader)).status == "accepted"
    storage.put_digests.clear()
    digest = digest_bytes(_CARRIED)
    _object_path(target.root, digest).unlink()
    run = await _new_run(session, users["admin"], target.manifest_digest)
    scope = session_scope_for(session)

    async def publish(*, replay: bool = False) -> ImportReport:
        """Run the real import with the stored predecessor decision."""
        if replay:
            await session.refresh(run)
        wrapper = PredecessorCheckingPublisher(
            publisher, scope, storage, ImportLimits(), run, replay=replay
        )
        return await _publish(target, wrapper, reader, sparse=True)

    assert (await publish()).status == "accepted"
    assert storage.generation_reads.count((digest, len(_CARRIED))) == 1
    assert sorted(storage.put_digests) == sorted(new)

    storage.generation_reads.clear()
    assert (await publish(replay=True)).status == "duplicate"
    assert storage.generation_reads == []

    storage.generations[digest] = 2
    storage._path_for(digest).write_bytes(b"!" + _CARRIED[1:])
    for _ in range(2):
        result = await publish(replay=True)
        assert result.status == "refused"
        assert [item.code for item in result.diagnostics] == ["publication_conflict"]
    assert storage.generation_reads == [(digest, len(_CARRIED))] * 2

    storage.generation_reads.clear()
    storage.generations[digest] = 3
    storage._path_for(digest).write_bytes(_CARRIED)
    assert (await publish(replay=True)).status == "duplicate"
    assert storage.generation_reads == [(digest, len(_CARRIED))]

    storage.generation_reads.clear()
    storage.generation_namespace = "gcs://different-bucket/sha256"
    assert (await publish(replay=True)).status == "duplicate"
    assert storage.generation_reads.count((digest, len(_CARRIED))) == 1


async def test_concurrent_generation_proofs_insert_one_empty_object_row(
    isolated_engine: AsyncEngine, tmp_path: Path
) -> None:
    """Two cold checks can verify the same generation and commit one proof."""
    barrier = asyncio.Barrier(2)

    class ConcurrentStorage(_VersionedStorage):
        """Synchronize cold readers just before they can insert proofs."""

        async def object_generations(
            self, expected_sizes: Mapping[str, int]
        ) -> dict[str, int] | None:
            """Wait at the live recheck until both attempts have read the object."""
            if self.generation_reads:
                # Neither check can insert until both have observed a cache miss.
                await barrier.wait()
            return await super().object_generations(expected_sizes)

    first = ConcurrentStorage(tmp_path / "cas")
    second = ConcurrentStorage(tmp_path / "cas")
    stored = await first.put_bytes(b"")
    sizes = {stored.digest: 0}
    carried = frozenset(sizes)
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    proof = DatasetCasGenerationProof
    async with asyncio.timeout(10):
        results = await asyncio.gather(
            verify_carried_generations(first, sessions.begin, sizes, carried),
            verify_carried_generations(second, sessions.begin, sizes, carried),
        )
    assert results == [True, True]
    assert first.generation_reads == second.generation_reads == [(stored.digest, 0)]
    async with sessions() as session:
        counts = await session.execute(
            sa.select(proof.generation, proof.size_bytes).where(
                proof.namespace == first.generation_namespace,
                proof.digest == stored.digest,
            )
        )
        assert counts.all() == [(1, 0)]


@pytest.mark.parametrize("operation", ["publish", "replay", "license_update"])
@pytest.mark.parametrize("same_size", [False, True], ids=["truncated", "same-size"])
async def test_sparse_publication_refuses_a_corrupt_unopened_carried_diagnostic(
    session: AsyncSession,
    users: dict[str, str],
    publisher_factory: PublisherFactory,
    tmp_path: Path,
    operation: str,
    same_size: bool,
) -> None:
    """Refuse carried diagnostics whose bytes disagree with their inventory."""
    payload = b'{"category":"converter_crash"}\n'
    diagnostic = digest_bytes(payload)
    fixtures = []
    for version in ("1.0.0", "1.0.1"):
        fixture, _ = _version(tmp_path / version, version)
        document = json.loads((fixture.root / MANIFEST_NAME).read_bytes())
        assert write_object(fixture.root, payload) == diagnostic
        document["objects"].append(
            dict(
                content_type="application/json",
                digest=diagnostic,
                kind="diagnostic",
                size_bytes=len(payload),
            )
        )
        document["objects"].sort(key=lambda record: record["digest"])
        document["conversion_failures"] = [
            dict(
                category="converter_crash",
                diagnostic_digest=diagnostic,
                source_task_id="failed-source-task",
            )
        ]
        fixtures.append(
            CanonicalFixture(fixture.root, write_manifest(fixture.root, document))
        )
    base, target = fixtures
    storage = _MeasuredStorage(tmp_path / "cas")
    publisher = publisher_factory(storage)
    reader = LocalManifestReader()
    assert (await _publish(base, publisher, reader)).status == "accepted"

    _object_path(target.root, diagnostic).unlink()
    scope = session_scope_for(session)
    published_digest = target.manifest_digest
    run = await _new_run(session, users["admin"], target.manifest_digest)
    wrapper = PredecessorCheckingPublisher(
        publisher, scope, storage, ImportLimits(), run
    )
    if operation != "publish":
        assert (
            await _publish(target, wrapper, reader, sparse=True)
        ).status == "accepted"
    if operation == "replay":
        await session.refresh(run)
        assert run.reuse_base_manifest_digest == base.manifest_digest
        wrapper = PredecessorCheckingPublisher(
            publisher, scope, storage, ImportLimits(), run, replay=True
        )
    elif operation == "license_update":
        document = json.loads((target.root / MANIFEST_NAME).read_bytes())
        document["provenance"].update(
            license_expression="MIT", license_source="urn:ge:test:2910:license"
        )
        target = CanonicalFixture(target.root, write_manifest(target.root, document))
        run = await _new_run(session, users["admin"], target.manifest_digest)
        wrapper = PredecessorCheckingPublisher(
            publisher, scope, storage, ImportLimits(), run
        )
    damaged = payload[:-1] + b" " if same_size else payload[:-1]
    storage._path_for(diagnostic).write_bytes(damaged)

    result = await _publish(target, wrapper, reader, sparse=True)

    assert result.status == "refused", result
    assert [item.code for item in result.diagnostics] == ["publication_conflict"]
    attempts = await read_import_attempts(session, target.manifest_digest)
    assert [attempt.status for attempt in attempts] == (
        ["accepted", "refused"] if operation == "replay" else ["refused"]
    )
    assert attempts[-1].dataset_id is None
    publication = await session.scalar(
        sa.select(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.manifest_digest == published_digest
        )
    )
    if operation == "publish":
        assert publication is None
    else:
        assert publication is not None
        assert (publication.license_expression, publication.license_source) == (
            "UNKNOWN",
            None,
        )
        if operation == "replay":
            assert publication.dataset_id == attempts[0].dataset_id


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        ("manifest", "manifest_digest_mismatch"),
        ("layer", "member_replaced"),
        ("carried-layer", "publication_conflict"),
        ("oversized-layer", "publication_conflict"),
        ("link", "path_forbidden"),
        ("missing", "publication_conflict"),
        ("corrupt", "publication_conflict"),
        ("trailing", "publication_conflict"),
        ("size", "task_digest_mismatch"),
        ("kind", "task_digest_mismatch"),
        ("mode", "task_identity_conflict"),
    ],
)
async def test_sparse_import_refuses_unverified_content_before_new_publication(
    session: AsyncSession,
    users: dict[str, str],
    publisher_factory: PublisherFactory,
    tmp_path: Path,
    damage: str,
    code: str,
) -> None:
    """Refuse bad target claims and missing carry before writing a publication."""
    base, _ = _version(tmp_path / "base", "1.0.0")
    target, _ = _version(
        tmp_path / "target",
        "1.0.1",
        change_bytes=damage != "mode",
        mode=damage == "mode",
    )
    storage = _MeasuredStorage(tmp_path / "cas")
    publisher = publisher_factory(storage)
    assert (await _publish(base, publisher, LocalManifestReader())).status == "accepted"
    document = json.loads((target.root / MANIFEST_NAME).read_bytes())
    if damage == "manifest":
        document["dataset"]["description"] = "Forged target description"
        write_manifest(target.root, document)
    elif damage == "layer":
        layer = _object_path(
            target.root, document["tasks"][0]["bundle_manifest_digest"]
        )
        original = layer.read_bytes()
        layer.unlink()
        layer.write_bytes(original.replace(b'"mode":"0644"', b'"mode":"0755"', 1))
        assert layer.read_bytes() != original
    elif damage in {"carried-layer", "oversized-layer"}:
        digest = document["tasks"][1]["bundle_manifest_digest"]
        path = storage._path_for(digest)
        layer = path.read_bytes()
        path.write_bytes(
            layer + b"x" if damage == "oversized-layer" else b"x" + layer[1:]
        )
    elif damage == "link":
        task = document["tasks"][0]
        layer = task["bundle_manifest_digest"]
        entries = decode_layer_manifest(_object_path(target.root, layer).read_bytes())
        linked = encode_layer_manifest(
            [
                replace(entry, link="../instruction.md")
                if entry.path == "tests/test.sh"
                else entry
                for entry in entries
            ]
        )
        digest = write_object(target.root, linked)
        task["bundle_manifest_digest"] = digest
        for record in document["objects"]:
            if record["digest"] == layer:
                record.update(digest=digest, size_bytes=len(linked))
        document["objects"].sort(key=lambda record: record["digest"])
        target = CanonicalFixture(target.root, write_manifest(target.root, document))
    elif damage == "missing":
        await storage.delete(digest_bytes(_CARRIED))
    elif damage in {"corrupt", "trailing"}:
        second = target.root / document["tasks"][1]["bundle_path"] / "instruction.md"
        data = second.read_bytes()
        wrong = data + b"x" if damage == "trailing" else bytes([data[0] ^ 1]) + data[1:]
        storage._path_for(digest_bytes(data)).write_bytes(wrong)
    elif damage in {"size", "kind"}:
        shared_digest = digest_bytes(_CARRIED)
        record = next(
            item for item in document["objects"] if item["digest"] == shared_digest
        )
        if damage == "size":
            record["size_bytes"] += 1
        else:
            record["kind"] = "evidence"
        target = CanonicalFixture(target.root, write_manifest(target.root, document))

    run = await _new_run(session, users["admin"], target.manifest_digest)
    wrapper = PredecessorCheckingPublisher(
        publisher, session_scope_for(session), storage, ImportLimits(), run
    )
    result = await _publish(target, wrapper, LocalManifestReader(), sparse=True)
    assert result.status == "refused", result
    assert [item.code for item in result.diagnostics] == [code]
    assert (
        await session.scalar(
            sa.select(CanonicalDatasetPublication).where(
                CanonicalDatasetPublication.manifest_digest == target.manifest_digest
            )
        )
        is None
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


async def test_enabled_reuse_without_predecessor_runs_full_object_validation(
    session: AsyncSession,
    users: dict[str, str],
    publisher_factory: PublisherFactory,
    tmp_path: Path,
) -> None:
    """An enabled first release persists full and validates its own envelope."""
    target, _ = _version(tmp_path / "target", "1.0.0")
    storage = _MeasuredStorage(tmp_path / "cas")
    run = await _new_run(session, users["admin"], target.manifest_digest)
    wrapper = PredecessorCheckingPublisher(
        publisher_factory(storage),
        session_scope_for(session),
        storage,
        ImportLimits(),
        run,
    )
    reader = LocalManifestReader()

    accepted = await _publish(target, wrapper, reader, sparse=True)
    assert accepted.status == "accepted"
    assert accepted.task_total == 2
    await session.refresh(run)
    assert (
        run.reuse_base_decided,
        run.reuse_base_dataset_id,
        run.reuse_base_manifest_digest,
    ) == (
        True,
        None,
        None,
    )

    _object_path(target.root, digest_bytes(_CARRIED)).unlink()
    refused = await _publish(target, wrapper, reader, sparse=True)
    assert refused.status == "refused"
    assert [item.code for item in refused.diagnostics] == ["manifest_schema_invalid"]


@pytest.mark.parametrize("mismatch", ["size", "kind"])
async def test_reuse_stages_a_matching_digest_with_different_inventory(
    publisher_factory: PublisherFactory, tmp_path: Path, mismatch: str
) -> None:
    """A carried digest also needs matching metadata in the predecessor."""
    base, _ = _version(tmp_path / "base", "1.0.0")
    target, _ = _version(tmp_path / "target", "1.0.1")
    storage = _MeasuredStorage(tmp_path / "cas")
    publisher = publisher_factory(storage)
    reader = LocalManifestReader()
    assert (await _publish(base, publisher, reader)).status == "accepted"
    storage.put_digests.clear()

    digest = digest_bytes(_CARRIED)
    document = json.loads((base.root / MANIFEST_NAME).read_bytes())
    record = next(item for item in document["objects"] if item["digest"] == digest)
    if mismatch == "size":
        record["size_bytes"] += 1
    else:
        record["kind"] = "evidence"
    changed_digest = write_manifest(base.root, document)
    limits = ImportLimits()
    predecessor = verify_stored_manifest(
        (base.root / MANIFEST_NAME).read_bytes(), changed_digest, limits
    )

    async def prepare_reuse(
        manifest: HarborDatasetManifestV1, expected_digest: str
    ) -> DatasetReusePlan:
        """Return the predecessor inventory at the existing resolver boundary."""
        assert manifest.dataset.version == "1.0.1"
        assert expected_digest == target.manifest_digest
        return DatasetReusePlan(predecessor, storage, publisher)

    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=reader,
        publisher=publisher,
        limits=limits,
        prepare_reuse=prepare_reuse,
    )
    result = await importer.import_harbor_dataset(
        ManifestLocation(target.root), target.manifest_digest
    )

    assert result.status == "accepted"
    assert storage.put_digests == [digest]
