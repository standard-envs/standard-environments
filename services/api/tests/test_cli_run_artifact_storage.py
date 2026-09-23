"""Durable snapshots for accepted historical Harbor trials."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from uuid import uuid4

import pytest

import ge_api.services.cli_run_artifact_storage as artifact_storage
import ge_api.services.trial_artifacts as trial_artifacts
from ge_api.services.cli_run_artifact_storage import (
    StoredCliTrialArtifacts,
    store_cli_trial_artifacts,
)
from ge_api.services.cli_run_import import (
    CliRunImportConflict,
    _recover_snapshot_files,
    _snapshot_files,
    attach_stored_cli_artifacts,
)
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    _archive_members,
    _Entry,
    list_artifacts,
    resolve_retained_output_dir,
    resolve_retained_output_lease,
)
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import bundle_path, digest_from_bundle_path
from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.layer_manifest import decode_layer_manifest
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    make_stream_ref,
    write_authoritative,
    write_meta,
)


def _write_source(root: Path) -> tuple[Path, Path, str]:
    job = root / "source-job"
    trial_name = "task-a__trial"
    trial = job / trial_name
    (trial / "agent").mkdir(parents=True)
    (trial / "verifier").mkdir()
    (trial / "artifacts").mkdir()
    (trial / "agent/trajectory.json").write_text('{"steps": []}\n')
    (trial / "agent/codex.txt").write_text("completed\n")
    (trial / "verifier/reward.json").write_text('{"reward": 1.0}\n')
    (trial / "verifier/reward-details.json").write_text(
        '{"criteria": [{"name": "correct", "reward": 1.0}]}\n'
    )
    (trial / "artifacts/manifest.json").write_text("[]\n")
    (trial / "result.json").write_text('{"id": "trial"}\n')
    (job / "job.log").write_text("historical harbor log\n")
    # Retained CLI jobs are commonly group-writable. The served snapshot must
    # not inherit that mode because the trace reader deliberately rejects it.
    (trial / "agent/trajectory.json").chmod(0o664)
    return job, trial, trial_name


def _archive_entry(root: Path, members: list[tarfile.TarInfo]) -> _Entry:
    root.mkdir(mode=0o700)
    archive_path = root / "output.tar.gz"
    with tarfile.open(archive_path, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        for member in members:
            payload = b"x" if member.isfile() else None
            archive.addfile(
                member, io.BytesIO(payload) if payload is not None else None
            )
    archive_path.chmod(0o600)
    return _Entry(
        name=archive_path.name,
        kind="output-archive",
        root=root,
        segments=(),
        filename=archive_path.name,
    )


def test_archive_listing_counts_non_file_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directories = []
    for index in range(3):
        member = tarfile.TarInfo(f"directory-{index}/")
        member.type = tarfile.DIRTYPE
        directories.append(member)
    file_member = tarfile.TarInfo("answer.txt")
    file_member.size = 1
    entry = _archive_entry(tmp_path / "archive", [*directories, file_member])
    monkeypatch.setattr(trial_artifacts, "MAX_OUTPUT_MEMBERS", 2)

    assert _archive_members(entry) is None


def test_archive_listing_bounds_decompressed_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_name = tarfile.TarInfo("directory/" + "x" * 5000)
    long_name.type = tarfile.DIRTYPE
    entry = _archive_entry(tmp_path / "archive", [long_name])
    monkeypatch.setattr(trial_artifacts, "MAX_OUTPUT_ARCHIVE_HEADER_BYTES", 512)

    assert _archive_members(entry) is None


def test_reservation_registry_snapshot_blocks_concurrent_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot_started = threading.Event()
    release_snapshot = threading.Event()
    writer_finished = threading.Event()

    class _BlockingReservations(dict):
        def items(self):
            snapshot_started.set()
            assert release_snapshot.wait(1)
            return super().items()

    monkeypatch.setattr(
        trial_artifacts, "_ARTIFACT_CACHE_RESERVATIONS", _BlockingReservations()
    )
    cache = tmp_path / "cache"
    (cache / ".materialisation-locks").mkdir(parents=True)
    reservation = (tmp_path / "reservation").open("a+b")

    reader = threading.Thread(
        target=trial_artifacts._active_artifact_cache_reservations,
        args=(cache,),
    )

    def write_reservation() -> None:
        trial_artifacts._set_artifact_cache_reservation(
            reservation, required_bytes=1, required_files=1
        )
        writer_finished.set()

    writer = threading.Thread(target=write_reservation)
    reader.start()
    assert snapshot_started.wait(1)
    writer.start()
    assert not writer_finished.wait(0.05)
    release_snapshot.set()
    reader.join(1)
    writer.join(1)

    assert not reader.is_alive()
    assert not writer.is_alive()
    assert writer_finished.is_set()
    reservation.close()


@pytest.mark.asyncio
async def test_retained_snapshot_path_is_portable_across_hosts(tmp_path: Path) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    shutil.copyfile(source_job / "job.log", snapshot / "harbor.log")
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=storage,
        artifact_cache_root=tmp_path / "api-cache",
    )

    assert resolved == bundle_path(tmp_path / "api-cache", stored.digest)
    assert (resolved / trial_name / "agent/trajectory.json").is_file()
    assert (resolved / "harbor.log").read_text() == "historical harbor log\n"


@pytest.mark.asyncio
async def test_concurrent_retained_snapshot_recovery_converges(tmp_path: Path) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    shutil.copyfile(source_job / "job.log", snapshot / "harbor.log")
    backing_storage = LocalFileStorage(tmp_path / "object-store")
    stored = await backing_storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")
    cache = tmp_path / "api-cache"

    class _CountingStorage:
        def __init__(self) -> None:
            self.prefix_reads = 0

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            self.prefix_reads += 1
            await asyncio.sleep(0.01)
            return await backing_storage.get_prefix(digest, max_bytes)

        async def materialise_dir(self, digest: str, target: Path) -> None:
            await backing_storage.materialise_dir(digest, target)

        async def extract_dir(self, digest: str, target: Path) -> None:
            await backing_storage.extract_dir(digest, target)

    storage = _CountingStorage()

    first, second = await asyncio.gather(
        resolve_retained_output_dir(
            importer_path, storage=storage, artifact_cache_root=cache
        ),
        resolve_retained_output_dir(
            importer_path, storage=storage, artifact_cache_root=cache
        ),
    )

    assert first == second == bundle_path(cache, stored.digest)
    assert (first / trial_name / "agent/trajectory.json").is_file()
    assert storage.prefix_reads == 1


@pytest.mark.asyncio
async def test_cold_snapshot_download_does_not_block_unrelated_warm_lease(
    tmp_path: Path,
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    backing_storage = LocalFileStorage(tmp_path / "object-store")
    stored = []
    for label in ("cold", "warm"):
        snapshot = tmp_path / f"snapshot-{label}"
        shutil.copytree(source_trial, snapshot / trial_name)
        (snapshot / trial_name / f"{label}.txt").write_text(label)
        stored.append(await backing_storage.put_dir_layered(snapshot))
    cache = tmp_path / "api-cache"
    warm_path = Path("/other-host") / stored[1].digest.replace(":", "-")
    await resolve_retained_output_dir(
        warm_path, storage=backing_storage, artifact_cache_root=cache
    )

    download_started = asyncio.Event()
    release_download = asyncio.Event()

    class _BlockingStorage:
        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            return await backing_storage.get_prefix(digest, max_bytes)

        async def materialise_dir(self, digest: str, target: Path) -> None:
            if digest == stored[0].digest:
                download_started.set()
                await release_download.wait()
            await backing_storage.materialise_dir(digest, target)

        async def extract_dir(self, digest: str, target: Path) -> None:
            await backing_storage.extract_dir(digest, target)

    storage = _BlockingStorage()
    cold_path = Path("/other-host") / stored[0].digest.replace(":", "-")
    cold = asyncio.create_task(
        resolve_retained_output_lease(
            cold_path, storage=storage, artifact_cache_root=cache
        )
    )
    await download_started.wait()

    warm, _, _, warm_lease = await asyncio.wait_for(
        resolve_retained_output_lease(
            warm_path, storage=storage, artifact_cache_root=cache
        ),
        timeout=0.5,
    )

    assert warm == bundle_path(cache, stored[1].digest)
    assert warm_lease is not None
    warm_lease.close()
    release_download.set()
    _, _, _, cold_lease = await cold
    assert cold_lease is not None
    cold_lease.close()


@pytest.mark.asyncio
async def test_parallel_cold_downloads_reserve_cache_capacity(tmp_path: Path) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    backing_storage = LocalFileStorage(tmp_path / "object-store")
    stored = []
    logical_sizes = []
    for label in ("first", "second"):
        snapshot = tmp_path / f"snapshot-{label}"
        shutil.copytree(source_trial, snapshot / trial_name)
        (snapshot / trial_name / f"{label}.txt").write_text(label)
        stored.append(await backing_storage.put_dir_layered(snapshot))
        logical_sizes.append(
            sum(path.stat().st_size for path in snapshot.rglob("*") if path.is_file())
        )

    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class _BlockingStorage:
        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            return await backing_storage.get_prefix(digest, max_bytes)

        async def materialise_dir(self, digest: str, target: Path) -> None:
            if digest == stored[0].digest:
                first_started.set()
                await release_first.wait()
            await backing_storage.materialise_dir(digest, target)

        async def extract_dir(self, digest: str, target: Path) -> None:
            await backing_storage.extract_dir(digest, target)

    storage = _BlockingStorage()
    cache = tmp_path / "api-cache"
    paths = [Path("/other-host") / item.digest.replace(":", "-") for item in stored]
    limit = max(logical_sizes)
    first = asyncio.create_task(
        resolve_retained_output_dir(
            paths[0],
            storage=storage,
            artifact_cache_root=cache,
            max_snapshot_bytes=limit,
            max_cache_bytes=limit,
        )
    )
    await first_started.wait()

    second = await asyncio.wait_for(
        resolve_retained_output_dir(
            paths[1],
            storage=storage,
            artifact_cache_root=cache,
            max_snapshot_bytes=limit,
            max_cache_bytes=limit,
        ),
        timeout=0.5,
    )

    assert second == paths[1]
    release_first.set()
    assert (await first).is_dir()


def test_cross_process_reservation_counts_against_cache_capacity(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "api-cache"
    locks = cache / ".materialisation-locks"
    locks.mkdir(parents=True)
    active_download = cache / ".downloads/snapshot-active"
    active_download.mkdir(parents=True)
    lock_path = locks / f"sha256-{'a' * 64}"
    script = """
import fcntl, json, pathlib, sys
path = pathlib.Path(sys.argv[1])
with path.open('a+b') as handle:
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    reservation = {'bytes': 8, 'files': 2, 'download': 'snapshot-active'}
    handle.write(json.dumps(reservation).encode())
    handle.flush()
    print('ready', flush=True)
    sys.stdin.read(1)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        assert not trial_artifacts._artifact_cache_has_capacity(
            cache,
            required_bytes=3,
            max_bytes=10,
            required_files=1,
            max_files=2,
        )
        assert active_download.is_dir()
    finally:
        if process.stdin is not None:
            process.stdin.write("x")
            process.stdin.close()
        process.wait(timeout=5)


def test_cache_admission_reclaims_abandoned_download(tmp_path: Path) -> None:
    cache = tmp_path / "api-cache"
    abandoned = cache / ".downloads/snapshot-abandoned"
    abandoned.mkdir(parents=True)
    (abandoned / "partial").write_bytes(b"partial")

    assert trial_artifacts._artifact_cache_has_capacity(
        cache,
        required_bytes=1,
        max_bytes=1,
        required_files=1,
        max_files=1,
    )
    assert not abandoned.exists()


@pytest.mark.asyncio
async def test_materialisation_lock_registry_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "api-cache"
    monkeypatch.setattr(trial_artifacts, "_MATERIALISATION_LOCK_SHARDS", 4)

    for ordinal in range(100):
        digest = f"sha256:{ordinal:064x}"
        async with trial_artifacts._exclusive_snapshot_materialisation(cache, digest):
            pass

    locks = cache / ".materialisation-locks"
    assert len(tuple(locks.iterdir())) <= 4


def test_resolved_close_waits_for_an_active_reader(tmp_path: Path) -> None:
    handle = (tmp_path / "lease").open("a+b")
    lease = trial_artifacts.SnapshotLease(handle)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=tmp_path,
        job_dir=tmp_path,
        agent_name="codex",
        snapshot_lease=lease,
    )

    with lease.hold():
        resolved.close()
        assert not handle.closed

    assert handle.closed


@pytest.mark.asyncio
async def test_retained_snapshot_commit_failure_propagates(tmp_path: Path) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")

    async def fail_commit() -> None:
        raise RuntimeError("commit failed")

    with pytest.raises(RuntimeError, match="commit failed"):
        await resolve_retained_output_dir(
            importer_path,
            storage=storage,
            artifact_cache_root=tmp_path / "api-cache",
            before_recovery=fail_commit,
        )


@pytest.mark.asyncio
async def test_missing_retained_snapshot_keeps_unavailable_path(tmp_path: Path) -> None:
    importer_path = Path(f"/other-host/cache/sha256-{'a' * 64}")
    storage = LocalFileStorage(tmp_path / "empty-object-store")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=storage,
        artifact_cache_root=tmp_path / "api-cache",
    )

    assert resolved == importer_path
    assert not resolved.exists()


@pytest.mark.asyncio
async def test_retained_snapshot_storage_failure_keeps_unavailable_path(
    tmp_path: Path,
) -> None:
    importer_path = Path(f"/other-host/cache/sha256-{'a' * 64}")

    class _UnavailableStorage:
        async def get_prefix(self, _digest: str, _max_bytes: int) -> bytes:
            raise RuntimeError("object store unavailable")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=_UnavailableStorage(),
        artifact_cache_root=tmp_path / "api-cache",
    )

    assert resolved == importer_path


@pytest.mark.asyncio
async def test_retained_snapshot_cache_failure_keeps_unavailable_path(
    tmp_path: Path,
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")
    invalid_cache_root = tmp_path / "cache-is-a-file"
    invalid_cache_root.write_text("not a directory")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=storage,
        artifact_cache_root=invalid_cache_root,
    )

    assert resolved == importer_path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit", [{"max_snapshot_bytes": 1}, {"max_snapshot_files": 1}]
)
async def test_retained_snapshot_larger_than_read_budget_is_not_materialised(
    tmp_path: Path, limit: dict[str, int]
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=storage,
        artifact_cache_root=tmp_path / "api-cache",
        max_cache_bytes=1024**3,
        **limit,
    )

    assert resolved == importer_path
    assert not bundle_path(tmp_path / "api-cache", stored.digest).exists()


@pytest.mark.asyncio
async def test_retained_snapshot_entry_budget_counts_empty_directories(
    tmp_path: Path,
) -> None:
    snapshot = tmp_path / "snapshot"
    (snapshot / "one" / "two" / "three").mkdir(parents=True)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=storage,
        artifact_cache_root=tmp_path / "api-cache",
        max_snapshot_files=2,
    )

    assert resolved == importer_path


@pytest.mark.asyncio
async def test_retained_snapshot_cache_evicts_only_an_unleased_lru_snapshot(
    tmp_path: Path,
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = []
    logical_sizes = []
    for label in ("first", "second"):
        snapshot = tmp_path / f"snapshot-{label}"
        shutil.copytree(source_trial, snapshot / trial_name)
        (snapshot / trial_name / f"{label}.txt").write_text(label)
        stored.append(await storage.put_dir_layered(snapshot))
        logical_sizes.append(
            sum(path.stat().st_size for path in snapshot.rglob("*") if path.is_file())
        )
    cache = tmp_path / "api-cache"
    limit = max(logical_sizes)

    first = await resolve_retained_output_dir(
        Path("/other-host") / stored[0].digest.replace(":", "-"),
        storage=storage,
        artifact_cache_root=cache,
        max_snapshot_bytes=limit,
        max_cache_bytes=limit,
    )
    second_path = Path("/other-host") / stored[1].digest.replace(":", "-")
    leased = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=first / trial_name,
        job_dir=first,
        agent_name="codex",
        cache_root=cache,
        snapshot_digest=stored[0].digest,
    )
    with leased.cache_lease():
        blocked = await resolve_retained_output_dir(
            second_path,
            storage=storage,
            artifact_cache_root=cache,
            max_snapshot_bytes=limit,
            max_cache_bytes=limit,
        )
        assert first.is_dir()
    second = await resolve_retained_output_dir(
        second_path,
        storage=storage,
        artifact_cache_root=cache,
        max_snapshot_bytes=limit,
        max_cache_bytes=limit,
    )

    assert blocked == second_path
    assert second.is_dir()
    assert not first.exists()


@pytest.mark.asyncio
async def test_resolved_snapshot_lease_closes_the_admission_eviction_gap(
    tmp_path: Path,
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = []
    sizes = []
    for label in ("first", "second"):
        snapshot = tmp_path / f"snapshot-{label}"
        shutil.copytree(source_trial, snapshot / trial_name)
        (snapshot / trial_name / f"{label}.txt").write_text(label)
        stored.append(await storage.put_dir_layered(snapshot))
        sizes.append(
            sum(path.stat().st_size for path in snapshot.rglob("*") if path.is_file())
        )
    cache = tmp_path / "api-cache"
    limit = max(sizes)

    first, _, _, first_lease = await resolve_retained_output_lease(
        Path("/other-host") / stored[0].digest.replace(":", "-"),
        storage=storage,
        artifact_cache_root=cache,
        max_snapshot_bytes=limit,
        max_cache_bytes=limit,
    )
    assert first_lease is not None
    second_path = Path("/other-host") / stored[1].digest.replace(":", "-")
    blocked, _, _, blocked_lease = await resolve_retained_output_lease(
        second_path,
        storage=storage,
        artifact_cache_root=cache,
        max_snapshot_bytes=limit,
        max_cache_bytes=limit,
    )
    assert blocked == second_path
    assert blocked_lease is None
    first_lease.close()

    second, _, _, second_lease = await resolve_retained_output_lease(
        second_path,
        storage=storage,
        artifact_cache_root=cache,
        max_snapshot_bytes=limit,
        max_cache_bytes=limit,
    )

    assert second.is_dir()
    assert not first.exists()
    assert second_lease is not None
    second_lease.close()
    first_lease_path = cache / ".leases" / stored[0].digest.replace(":", "-")
    assert not first_lease_path.exists()


@pytest.mark.asyncio
async def test_retained_snapshot_cache_counts_abandoned_materialisation(
    tmp_path: Path,
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    logical_size = sum(
        path.stat().st_size for path in snapshot.rglob("*") if path.is_file()
    )
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")
    cache = tmp_path / "api-cache"
    abandoned = cache / ".materialising-dead"
    abandoned.mkdir(parents=True)
    (abandoned / "payload").write_bytes(b"x")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=storage,
        artifact_cache_root=cache,
        max_snapshot_bytes=logical_size,
        max_cache_bytes=logical_size,
    )

    assert resolved == importer_path
    assert not bundle_path(cache, stored.digest).exists()


@pytest.mark.asyncio
async def test_warm_retained_snapshot_cache_does_not_read_storage(
    tmp_path: Path,
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")
    cache = tmp_path / "api-cache"
    first = await resolve_retained_output_dir(
        importer_path, storage=storage, artifact_cache_root=cache
    )

    class _UnavailableStorage:
        async def get_prefix(self, _digest: str, _max_bytes: int) -> bytes:
            raise AssertionError("warm cache must not read storage")

    second = await resolve_retained_output_dir(
        importer_path, storage=_UnavailableStorage(), artifact_cache_root=cache
    )

    assert second == first


@pytest.mark.parametrize(
    "limit_name",
    [
        "max_snapshot_bytes",
        "max_cache_bytes",
        "max_snapshot_files",
        "max_cache_files",
    ],
)
@pytest.mark.asyncio
async def test_warm_retained_snapshot_obeys_lowered_limits_without_storage(
    tmp_path: Path, limit_name: str
) -> None:
    _source_job, source_trial, trial_name = _write_source(tmp_path)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source_trial, snapshot / trial_name)
    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_dir_layered(snapshot)
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")
    cache = tmp_path / "api-cache"
    await resolve_retained_output_dir(
        importer_path, storage=storage, artifact_cache_root=cache
    )
    logical_bytes = sum(
        child.stat().st_size for child in snapshot.rglob("*") if child.is_file()
    )
    entries = sum(1 for _child in snapshot.rglob("*"))
    lowered = logical_bytes - 1 if limit_name.endswith("bytes") else entries - 1

    class _UnavailableStorage:
        async def get_prefix(self, _digest: str, _max_bytes: int) -> bytes:
            raise AssertionError("warm cache limit checks must not read storage")

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=_UnavailableStorage(),
        artifact_cache_root=cache,
        **{limit_name: lowered},
    )

    assert resolved == importer_path
    assert not bundle_path(cache, stored.digest).exists()


@pytest.mark.asyncio
async def test_retained_snapshot_manifest_read_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_api.services import trial_artifacts

    storage = LocalFileStorage(tmp_path / "object-store")
    stored = await storage.put_bytes(b"123456789")
    importer_path = Path("/other-host/cache") / stored.digest.replace(":", "-")
    monkeypatch.setattr(trial_artifacts, "_MAX_ARTIFACT_MANIFEST_BYTES", 8)

    resolved = await resolve_retained_output_dir(
        importer_path,
        storage=storage,
        artifact_cache_root=tmp_path / "api-cache",
    )

    assert resolved == importer_path


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_uploads_and_materialises_complete_snapshot(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    storage = LocalFileStorage(tmp_path / "object-store")
    cache = tmp_path / "artifact-cache"

    first = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )
    second = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    assert first.snapshot_digest == second.snapshot_digest
    assert first.trial_digest == second.trial_digest
    assert first.snapshot_digest != first.trial_digest
    assert first.output_dir == second.output_dir
    assert digest_from_bundle_path(first.output_dir) == first.snapshot_digest
    assert first.snapshot_files == _snapshot_files(first.output_dir)
    assert strict_tree_digest(first.output_dir / trial_name) == first.trial_digest
    assert (first.output_dir / trial_name / "agent/trajectory.json").is_file()
    assert (first.output_dir / trial_name / "agent/codex.txt").is_file()
    assert (first.output_dir / trial_name / "verifier/reward.json").is_file()
    assert (first.output_dir / trial_name / "verifier/reward-details.json").is_file()
    assert (first.output_dir / trial_name / "artifacts/manifest.json").is_file()
    assert (first.output_dir / trial_name / "result.json").is_file()
    assert (first.output_dir / "harbor.log").read_text() == "historical harbor log\n"
    mode = stat.S_IMODE(
        (first.output_dir / trial_name / "agent/trajectory.json").stat().st_mode
    )
    assert mode == 0o644
    listed = list_artifacts(
        ResolvedTrialArtifacts(
            trial_id=uuid4(),
            trial_dir=first.output_dir / trial_name,
            job_dir=first.output_dir,
            agent_name="codex",
        )
    )
    assert {artifact.name for artifact in listed} == {
        "agent/codex.txt",
        "agent/trajectory.json",
        "harbor.log",
        "verifier/reward-details.json",
    }


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_rebinds_live_stream_identity(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    source_ref = make_stream_ref(uuid4(), trial_name)
    trajectory = {"schema_version": "ATIF-v1.7", "steps": []}
    write_authoritative(source_trial, trajectory, stream_ref=source_ref)
    write_meta(
        source_trial,
        LiveStreamMeta(
            stream_ref=source_ref,
            trial_name=trial_name,
            agent_name="codex",
            state=LiveStreamState.COMPLETE,
        ),
    )
    projected_job_id = uuid4()

    stored = await store_cli_trial_artifacts(
        LocalFileStorage(tmp_path / "object-store"),
        tmp_path / "artifact-cache",
        projected_job_id=projected_job_id,
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    projected_trial = stored.output_dir / trial_name
    projected_ref = make_stream_ref(projected_job_id, trial_name)
    meta = json.loads((projected_trial / ".ge-live/meta.json").read_text())
    authoritative = json.loads(
        (projected_trial / ".ge-live/trajectory.json").read_text()
    )
    assert meta["stream_ref"] == projected_ref
    assert authoritative == {"stream_ref": projected_ref, "trajectory": trajectory}


@pytest.mark.asyncio
async def test_store_snapshot_file_limit_matches_the_layer_manifest(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    storage = LocalFileStorage(tmp_path / "object-store")
    cache = tmp_path / "artifact-cache"
    stored = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )
    manifest = decode_layer_manifest(await storage.get_bytes(stored.snapshot_digest))

    exact = await store_cli_trial_artifacts(
        storage,
        cache,
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
        max_snapshot_files=len(manifest),
    )
    assert exact.snapshot_digest == stored.snapshot_digest

    with pytest.raises(ValueError, match="configured limits"):
        await store_cli_trial_artifacts(
            storage,
            cache,
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            max_snapshot_files=len(manifest) - 1,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_obeys_shared_cache_capacity(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    cache = tmp_path / "artifact-cache"
    occupied = cache / "sha256-occupied"
    occupied.mkdir(parents=True)
    (occupied / "payload").write_bytes(b"x")

    with pytest.raises(ValueError, match="cache exceeds configured limits"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            cache,
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            max_cache_bytes=1,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_stops_before_copying_oversized_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    existing_bytes = sum(
        path.lstat().st_size
        for path in source_trial.rglob("*")
        if path.is_file() and not path.is_symlink()
    )
    oversized = source_trial / "zz-oversized.bin"
    oversized.write_bytes(b"x" * 4096)
    copyfile = artifact_storage.shutil.copyfile

    def guarded_copy(source, target, *, follow_symlinks=True):
        if Path(source) == oversized:
            pytest.fail("oversized source was copied before the limit refusal")
        return copyfile(source, target, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(artifact_storage.shutil, "copyfile", guarded_copy)
    with pytest.raises(ValueError, match="snapshot exceeds configured limits"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
            max_snapshot_bytes=existing_bytes,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_preserves_symlinks_without_dereferencing(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("must not enter snapshot\n")
    outside_dir = tmp_path / "private"
    outside_dir.mkdir()
    (outside_dir / "token").write_text("directory target secret\n")
    (source_trial / "agent/absolute-escape").symlink_to(outside)
    (source_trial / "agent/directory-escape").symlink_to(
        outside_dir, target_is_directory=True
    )
    (source_trial / "artifacts/relative-escape").symlink_to("../../../secret.txt")

    stored = await store_cli_trial_artifacts(
        LocalFileStorage(tmp_path / "object-store"),
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    snapshot_trial = stored.output_dir / trial_name
    assert not (snapshot_trial / "agent/absolute-escape").exists()
    assert not (snapshot_trial / "agent/directory-escape").exists()
    assert not (snapshot_trial / "artifacts/relative-escape").exists()
    assert "must not enter snapshot" not in "".join(
        path.read_text(errors="ignore")
        for path in snapshot_trial.rglob("*")
        if path.is_file()
    )
    assert json.loads((snapshot_trial / ".ge-retained-symlinks.json").read_text()) == {
        "entries": [
            {
                "path": "agent/absolute-escape",
                "target": str(outside),
            },
            {
                "path": "agent/directory-escape",
                "target": str(outside_dir),
            },
            {
                "path": "artifacts/relative-escape",
                "target": "../../../secret.txt",
            },
        ],
        "schema_version": "ge.retained-symlinks/v1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence_path",
    [
        "result.json",
        "lock.json",
        "analysis.json",
        "artifacts/analysis.json",
        "agent/trajectory.json",
        "verifier/reward-errors.json",
        "steps/render/verifier/reward-details.json",
        "steps/render/verifier/reward-errors.json",
    ],
)
async def test_store_cli_trial_artifacts_refuses_symlinked_read_evidence(
    tmp_path: Path,
    evidence_path: str,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    evidence = source_trial / evidence_path
    evidence.parent.mkdir(parents=True, exist_ok=True)
    if evidence.exists():
        evidence.unlink()
    outside = tmp_path / "outside-evidence.json"
    outside.write_text("{}\n")
    evidence.symlink_to(outside)

    with pytest.raises(ValueError, match="evidence must be a regular path"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parent_path", ["steps", "steps/render", "steps/render/verifier"]
)
async def test_store_cli_trial_artifacts_refuses_symlinked_step_evidence_parent(
    tmp_path: Path,
    parent_path: str,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    outside = tmp_path / "outside-step"
    (outside / "render/verifier").mkdir(parents=True)
    (outside / "render/verifier/reward-details.json").write_text("{}\n")
    evidence_parent = source_trial / parent_path
    evidence_parent.parent.mkdir(parents=True, exist_ok=True)
    evidence_parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="evidence must be a regular path"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_still_refuses_special_files(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    os.mkfifo(source_trial / "agent/events")

    with pytest.raises(ValueError, match="regular paths"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
async def test_store_cli_trial_artifacts_refuses_reserved_manifest_symlink(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}\n")
    (source_trial / ".ge-retained-symlinks.json").symlink_to(outside)

    with pytest.raises(ValueError, match="reserved path"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


@pytest.mark.asyncio
async def test_missing_reward_details_is_reconstructed_from_exact_result_rewards(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.75}}})
    )
    (source_trial / "verifier/reward.json").write_text('{"reward": 0.75}\n')

    stored = await store_cli_trial_artifacts(
        LocalFileStorage(tmp_path / "object-store"),
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    details = json.loads(
        (stored.output_dir / trial_name / "verifier/reward-details.json").read_text()
    )
    assert details == {
        "reward": {
            "criteria": [
                {
                    "description": (
                        "Exact aggregate retained from Harbor result.json; the "
                        "original verifier emitted no criterion-level sidecar."
                    ),
                    "id": "historical_aggregate:reward",
                    "name": "reward",
                    "reasoning": (
                        "Aggregate reconstruction only; no per-clause judge "
                        "reasoning was present in the retained trial."
                    ),
                    "value": 0.75,
                }
            ],
            "kind": "historical-aggregate",
            "score": 0.75,
            "source": "verifier_result.rewards",
        }
    }


@pytest.mark.asyncio
async def test_a_registered_details_file_blocks_the_aggregate_reconstruction(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.5}}})
    )
    (source_trial / "verifier/reward.json").write_text('{"reward": 0.5}\n')
    # The shape AutomationBench's verifier writes (ticket 480).
    (source_trial / "verifier/assertion_results.json").write_text(
        json.dumps(
            [
                {
                    "type": "file_exists",
                    "passed": True,
                    "excluded": False,
                    "params": {"path": "/tmp/a"},
                },
                {
                    "type": "file_exists",
                    "passed": False,
                    "excluded": False,
                    "params": {"path": "/tmp/b"},
                },
            ]
        )
    )

    stored = await store_cli_trial_artifacts(
        LocalFileStorage(tmp_path / "object-store"),
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    verifier = stored.output_dir / trial_name / "verifier"
    assert not (verifier / "reward-details.json").exists()
    assert (verifier / "assertion_results.json").is_file()


@pytest.mark.asyncio
async def test_boolean_reward_sidecar_matches_harbor_numeric_aggregate(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"all_pass": 0.0, "reward": 0.0}}})
    )
    (source_trial / "verifier/reward.json").write_text(
        '{"all_pass": false, "reward": 0.0}\n'
    )

    stored = await store_cli_trial_artifacts(
        LocalFileStorage(tmp_path / "object-store"),
        tmp_path / "artifact-cache",
        projected_job_id=uuid4(),
        trial_name=trial_name,
        source_job_dir=source_job,
        source_trial_dir=source_trial,
    )

    details = json.loads(
        (stored.output_dir / trial_name / "verifier/reward-details.json").read_text()
    )
    assert details["all_pass"]["score"] == 0.0
    assert details["reward"]["score"] == 0.0


@pytest.mark.asyncio
async def test_boolean_reward_sidecar_still_rejects_a_numeric_disagreement(
    tmp_path: Path,
) -> None:
    source_job, source_trial, trial_name = _write_source(tmp_path)
    (source_trial / "verifier/reward-details.json").unlink()
    (source_trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"all_pass": 0.0}}})
    )
    (source_trial / "verifier/reward.json").write_text('{"all_pass": true}\n')

    with pytest.raises(ValueError, match="reward.json disagrees"):
        await store_cli_trial_artifacts(
            LocalFileStorage(tmp_path / "object-store"),
            tmp_path / "artifact-cache",
            projected_job_id=uuid4(),
            trial_name=trial_name,
            source_job_dir=source_job,
            source_trial_dir=source_trial,
        )


def test_attach_stored_artifacts_enriches_replay_without_changing_identity(
    tmp_path: Path,
) -> None:
    class Job:
        output_dir: str | None = None

    class Trial:
        artifacts_digest: str | None = None

    job = Job()
    trial = Trial()
    stored = type(
        "Stored",
        (),
        {
            "snapshot_digest": "sha256:" + "b" * 64,
            "trial_digest": "sha256:" + "a" * 64,
            "output_dir": tmp_path / "snapshot",
        },
    )()

    assert attach_stored_cli_artifacts(job, trial, stored) is True
    assert trial.artifacts_digest == stored.trial_digest
    assert job.output_dir == str(stored.output_dir)
    assert attach_stored_cli_artifacts(job, trial, stored) is False

    changed = type(
        "Stored",
        (),
        {
            "snapshot_digest": "sha256:" + "c" * 64,
            "trial_digest": "sha256:" + "d" * 64,
            "output_dir": tmp_path / "changed",
        },
    )()
    with pytest.raises(RuntimeError, match="artifact snapshot changed"):
        attach_stored_cli_artifacts(job, trial, changed)


def test_attach_allows_only_the_aggregate_details_snapshot_upgrade(
    tmp_path: Path,
) -> None:
    old = tmp_path / "old"
    new = tmp_path / "new"
    (old / "trial/verifier").mkdir(parents=True)
    (old / "trial/result.json").write_text("{}\n")
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").write_text(
        json.dumps(
            {
                "reward": {
                    "score": 1.0,
                    "kind": "historical-aggregate",
                    "source": "verifier_result.rewards",
                    "criteria": [
                        {
                            "id": "historical_aggregate:reward",
                            "value": 1.0,
                        }
                    ],
                }
            }
        )
    )

    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = StoredCliTrialArtifacts(
        snapshot_digest="sha256:" + "b" * 64,
        trial_digest="sha256:" + "c" * 64,
        output_dir=new,
    )

    assert attach_stored_cli_artifacts(job, trial, stored) is True
    assert trial.artifacts_digest == stored.trial_digest
    assert job.output_dir == str(new)


def _synthetic_sidecar_snapshot(root: Path, *, with_assertions: bool = True) -> None:
    """An older full-evidence import: the whole tree was copied, so the grader's
    assertion_results.json sits beside a synthetic reward-details.json."""
    (root / "trial/verifier").mkdir(parents=True)
    (root / "trial/result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.5}}})
    )
    (root / "trial/verifier/reward.json").write_text('{"reward": 0.5}\n')
    if with_assertions:
        (root / "trial/verifier/assertion_results.json").write_text(
            json.dumps(
                [
                    {
                        "type": "file_exists",
                        "passed": True,
                        "excluded": False,
                        "params": {},
                    }
                ]
            )
        )
    # The pre-480 reconstruction: it ran whenever reward-details.json was absent.
    budget = artifact_storage._SnapshotBudget(1024 * 1024, 100)
    payload = artifact_storage.historical_aggregate_payload(root / "trial")
    assert payload is not None
    budget.reserve(size=len(payload.encode()))
    (root / "trial/verifier/reward-details.json").write_text(payload)


def test_attach_allows_a_registered_details_file_to_replace_the_synthetic_sidecar(
    tmp_path: Path,
) -> None:
    old = tmp_path / "old"
    _synthetic_sidecar_snapshot(old)
    new = tmp_path / "new"
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").unlink()  # 480: no longer written

    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = StoredCliTrialArtifacts(
        snapshot_digest="sha256:" + "b" * 64,
        trial_digest="sha256:" + "c" * 64,
        output_dir=new,
    )

    assert attach_stored_cli_artifacts(job, trial, stored) is True
    assert job.output_dir == str(new)


@pytest.mark.parametrize(
    "drift",
    ["real-sidecar", "unregistered-file", "changed-result", "no-details-file"],
)
def test_attach_refuses_a_sidecar_removal_that_is_not_the_declared_repair(
    tmp_path: Path, drift: str
) -> None:
    old = tmp_path / "old"
    _synthetic_sidecar_snapshot(
        old, with_assertions=drift not in ("unregistered-file", "no-details-file")
    )
    if drift == "real-sidecar":
        (old / "trial/verifier/reward-details.json").write_text(
            '{"reward": {"score": 0.5, "criteria": [{"id": "a", "value": 0.5}]}}\n'
        )
    new = tmp_path / "new"
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").unlink()
    if drift == "unregistered-file":
        (new / "trial/verifier/notes.json").write_text("[]\n")
    if drift == "changed-result":
        (new / "trial/result.json").write_text(
            json.dumps({"verifier_result": {"rewards": {"reward": 1.0}}})
        )

    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = StoredCliTrialArtifacts(
        snapshot_digest="sha256:" + "b" * 64,
        trial_digest="sha256:" + "c" * 64,
        output_dir=new,
    )

    with pytest.raises(CliRunImportConflict):
        attach_stored_cli_artifacts(job, trial, stored)


@pytest.mark.asyncio
async def test_evicted_snapshots_can_authorize_aggregate_details_upgrade(
    tmp_path: Path,
) -> None:
    old = tmp_path / "old"
    (old / "trial/verifier").mkdir(parents=True)
    (old / "trial/result.json").write_text("{}\n")
    storage = LocalFileStorage(tmp_path / "object-store")
    uploaded = await storage.put_dir_layered(old)
    remote_path = f"/other-host/cache/{uploaded.digest.replace(':', '-')}"
    cache = tmp_path / "artifact-cache"
    previous_files = await _recover_snapshot_files(
        remote_path,
        storage=storage,
        artifact_cache_root=cache,
        max_snapshot_bytes=1024 * 1024,
        max_cache_bytes=1024 * 1024,
        max_snapshot_files=100,
        max_cache_files=100,
    )
    shutil.rmtree(cache)

    new = tmp_path / "new"
    shutil.copytree(old, new)
    (new / "trial/verifier/reward-details.json").write_text(
        json.dumps(
            {
                "reward": {
                    "score": 1.0,
                    "kind": "historical-aggregate",
                    "source": "verifier_result.rewards",
                    "criteria": [{"id": "historical_aggregate:reward", "value": 1.0}],
                }
            }
        )
    )
    new_files = _snapshot_files(new)
    shutil.rmtree(new)
    job = type("Job", (), {"output_dir": remote_path})()
    trial = type("Trial", (), {"artifacts_digest": "sha256:" + "a" * 64})()
    stored = StoredCliTrialArtifacts(
        snapshot_digest="sha256:" + "b" * 64,
        trial_digest="sha256:" + "c" * 64,
        output_dir=new,
        snapshot_files=new_files,
        historical_aggregate_details=frozenset({"trial/verifier/reward-details.json"}),
    )

    assert previous_files is not None
    assert new_files is not None
    assert attach_stored_cli_artifacts(
        job,
        trial,
        stored,
        previous_snapshot_files=previous_files,
    )


def test_attach_normalizes_the_legacy_outer_snapshot_digest(tmp_path: Path) -> None:
    snapshot_digest = "sha256:" + "a" * 64
    trial_digest = "sha256:" + "b" * 64
    stored = StoredCliTrialArtifacts(
        snapshot_digest=snapshot_digest,
        trial_digest=trial_digest,
        output_dir=tmp_path / "snapshot",
    )
    job = type("Job", (), {"output_dir": str(tmp_path / "missing-cache")})()
    trial = type("Trial", (), {"artifacts_digest": snapshot_digest})()

    assert attach_stored_cli_artifacts(job, trial, stored) is True
    assert trial.artifacts_digest == trial_digest
    assert job.output_dir == str(stored.output_dir)


def test_attach_rejects_changed_outer_snapshot_with_same_trial_tree(
    tmp_path: Path,
) -> None:
    old_snapshot_digest = "sha256:" + "a" * 64
    new_snapshot_digest = "sha256:" + "b" * 64
    trial_digest = "sha256:" + "c" * 64
    old = bundle_path(tmp_path, old_snapshot_digest)
    new = bundle_path(tmp_path, new_snapshot_digest)
    (old / "trial").mkdir(parents=True)
    (new / "trial").mkdir(parents=True)
    (old / "trial/result.json").write_text("{}\n")
    (new / "trial/result.json").write_text("{}\n")
    (old / "harbor.log").write_text("original\n")
    (new / "harbor.log").write_text("changed\n")
    job = type("Job", (), {"output_dir": str(old)})()
    trial = type("Trial", (), {"artifacts_digest": trial_digest})()
    stored = StoredCliTrialArtifacts(
        snapshot_digest=new_snapshot_digest,
        trial_digest=trial_digest,
        output_dir=new,
    )

    with pytest.raises(RuntimeError, match="artifact snapshot changed"):
        attach_stored_cli_artifacts(job, trial, stored)


async def test_typed_call_copy_drift_is_rejected_before_upload(tmp_path, monkeypatch):
    from ge_core.harbor.attempt_outcome import collect_agent_model_call_evidence

    job, trial, name = _write_source(tmp_path)
    path = trial / "agent/trajectory.json"
    path.write_text(
        json.dumps({"steps": [{"source": "agent", "model_name": "openai/gpt-oss"}]})
    )
    _, digest = collect_agent_model_call_evidence(trial)
    original_copy = artifact_storage._copy_regular_tree

    def changed_copy(source, target, budget):
        original_copy(source, target, budget)
        (target / "agent/trajectory.json").write_text('{"steps": []}')

    monkeypatch.setattr(artifact_storage, "_copy_regular_tree", changed_copy)
    storage = LocalFileStorage(tmp_path / "objects")
    writes = []

    async def unexpected_write(*args, **kwargs):
        writes.append(args)
        raise AssertionError("storage must not be written")

    monkeypatch.setattr(storage, "put_dir_layered", unexpected_write)
    with pytest.raises(
        ValueError, match="typed model-call evidence changed during copy"
    ):
        await store_cli_trial_artifacts(
            storage,
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name=name,
            source_job_dir=job,
            source_trial_dir=trial,
            expected_trajectory_digest=digest,
        )
    assert writes == []


@pytest.mark.parametrize("changed_file", ["result.json", "lock.json"])
async def test_full_typed_rescue_pins_copied_trial_identity(
    tmp_path, monkeypatch, changed_file
):
    from ge_api.services.cli_run_artifacts import _artifact_digest
    from ge_core.harbor.attempt_outcome import collect_agent_model_call_evidence

    job, trial, name = _write_source(tmp_path)
    (trial / "lock.json").write_text('{"task":{"digest":"original"}}')
    (trial / "agent/trajectory.json").write_text(
        '{"steps":[{"source":"agent","model_name":"model"}]}'
    )
    expected = _artifact_digest(trial / "result.json", trial / "lock.json")
    _, trajectory_digest = collect_agent_model_call_evidence(trial)
    original_copy = artifact_storage._copy_regular_tree

    def drift(source, destination, budget):
        original_copy(source, destination, budget)
        if source == trial:
            (destination / changed_file).write_text('{"copied_drift":true}')

    monkeypatch.setattr(artifact_storage, "_copy_regular_tree", drift)
    store = LocalFileStorage(tmp_path / "objects")
    writes = []

    async def forbidden(*args):
        writes.append(True)
        raise AssertionError("no CAS expected")

    monkeypatch.setattr(store, "put_dir_layered", forbidden)
    with pytest.raises(ValueError, match="typed-call trial identity changed"):
        await store_cli_trial_artifacts(
            store,
            tmp_path / "cache",
            projected_job_id=uuid4(),
            trial_name=name,
            source_job_dir=job,
            source_trial_dir=trial,
            expected_trial_digest=expected,
            expected_trajectory_digest=trajectory_digest,
        )
    assert writes == []
    assert _artifact_digest(trial / "result.json", trial / "lock.json") == expected


async def test_unrelated_full_snapshot_retains_existing_digest_behavior(tmp_path):
    job, trial, name = _write_source(tmp_path)
    store = LocalFileStorage(tmp_path / "objects")
    stored = await store_cli_trial_artifacts(
        store,
        tmp_path / "cache",
        projected_job_id=uuid4(),
        trial_name=name,
        source_job_dir=job,
        source_trial_dir=trial,
        expected_trial_digest="sha256:" + "0" * 64,
    )
    assert (stored.output_dir / name / "result.json").read_bytes() == (
        trial / "result.json"
    ).read_bytes()


def test_protected_projection_keeps_the_mapped_log_name(tmp_path: Path) -> None:
    """cline-cli writes `agent/cline.txt`; a protected real-agent snapshot must
    retain that file, not look for `agent/cline-cli.txt` (CodeRabbit, 417)."""
    source = tmp_path / "source"
    trial = source / "task-a__trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "agent/trajectory.json").write_text('{"steps": []}\n')
    (trial / "agent/cline.txt").write_text("completed\n")
    (trial / "result.json").write_text(
        json.dumps({"verifier_result": {"rewards": {"reward": 0.75}}})
    )
    staging = tmp_path / "staging"
    staging.mkdir()

    artifact_storage._protected_projection(
        staging, "task-a__trial", "real_agent", "cline-cli", None, source
    )

    assert (staging / "task-a__trial/agent/cline.txt").read_text() == "completed\n"
