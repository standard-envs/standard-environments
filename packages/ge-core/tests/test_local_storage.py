"""Content addressing has to be real, or dedup and reproducibility are fiction."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import json
import os
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from ge_core.adapters.factory import build_object_storage
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, StorageBackend, StorageSettings
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import drain


@pytest.fixture
def storage(tmp_path: Path) -> LocalFileStorage:
    return LocalFileStorage(tmp_path / "blobs")


def _write_tree(root: Path) -> Path:
    """A small bundle-shaped tree."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "instruction.md").write_text("Do the thing.\n")
    (root / "task.toml").write_text('version = "1.0"\n')
    (root / "tests").mkdir()
    (root / "tests" / "reward.toml").write_text("[scoring]\nmode = 'all_pass'\n")
    (root / "environment").mkdir()
    (root / "environment" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    return root


def test_satisfies_the_port(storage: LocalFileStorage) -> None:
    """Conformance is structural, so assert it rather than assume it."""
    assert isinstance(storage, ObjectStorage)


def test_upload_concurrency_is_exposed_and_must_be_positive(tmp_path: Path) -> None:
    """The bound a caller fans out by is the one the store was opened with."""
    assert LocalFileStorage(tmp_path / "default").upload_concurrency == 32
    assert (
        LocalFileStorage(tmp_path / "wide", upload_concurrency=8).upload_concurrency
        == 8
    )
    with pytest.raises(ValueError, match="upload_concurrency"):
        LocalFileStorage(tmp_path / "none", upload_concurrency=0)


@pytest.mark.parametrize("bound", [0, -1])
def test_a_non_positive_upload_concurrency_is_refused_when_settings_load(
    bound: int,
) -> None:
    """The setting is refused where it is declared, whichever backend reads it."""
    with pytest.raises(ValidationError):
        StorageSettings(upload_concurrency=bound)


def test_factory_gives_the_local_store_the_configured_upload_concurrency(
    tmp_path: Path,
) -> None:
    """The setting reaches the adapter, not just the settings object."""
    settings = Settings(
        data_dir=tmp_path / "data",
        storage=StorageSettings(backend=StorageBackend.LOCAL, upload_concurrency=4),
    )

    assert build_object_storage(settings).upload_concurrency == 4


async def test_digest_is_a_real_sha256(storage: LocalFileStorage) -> None:
    data = b"harbor bundle bytes"
    stored = await storage.put_bytes(data)

    assert stored.digest == f"sha256:{hashlib.sha256(data).hexdigest()}"
    assert stored.size_bytes == len(data)


async def test_get_prefix_reads_only_the_requested_leading_bytes(
    storage: LocalFileStorage,
) -> None:
    stored = await storage.put_bytes(b"leading and trailing bytes")

    assert await storage.get_prefix(stored.digest, 7) == b"leading"


async def test_identical_bytes_dedupe_to_one_blob(storage: LocalFileStorage) -> None:
    first = await storage.put_bytes(b"same content")
    second = await storage.put_bytes(b"same content")

    assert first.digest == second.digest
    blobs = [p for p in (storage._root / "sha256").rglob("*") if p.is_file()]
    assert len(blobs) == 1


async def test_different_bytes_get_different_digests(storage: LocalFileStorage) -> None:
    first = await storage.put_bytes(b"content a")
    second = await storage.put_bytes(b"content b")

    assert first.digest != second.digest


async def test_put_dir_is_deterministic(storage: LocalFileStorage, tmp_path: Path):
    """Two identical trees in different places must produce one digest.

    This is the property everything else leans on: without it, re-packing an
    unchanged bundle looks like a new version and dedup never fires.
    """
    first = await storage.put_dir(_write_tree(tmp_path / "one"))
    second = await storage.put_dir(_write_tree(tmp_path / "two"))

    assert first.digest == second.digest


async def test_put_dir_notices_a_changed_byte(
    storage: LocalFileStorage, tmp_path: Path
):
    tree = _write_tree(tmp_path / "bundle")
    before = await storage.put_dir(tree)

    (tree / "instruction.md").write_text("Do the other thing.\n")
    after = await storage.put_dir(tree)

    assert before.digest != after.digest


async def test_put_dir_extract_dir_round_trips(
    storage: LocalFileStorage, tmp_path: Path
):
    source = _write_tree(tmp_path / "bundle")
    stored = await storage.put_dir(source)

    target = tmp_path / "restored"
    await storage.extract_dir(stored.digest, target)

    original = {
        p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    restored = {
        p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()
    }
    assert restored == original


async def test_round_trip_digest_is_stable(storage: LocalFileStorage, tmp_path: Path):
    """Extracting and re-archiving must not change the digest.

    Guards the normalization: if permissions or mtimes leaked into the archive,
    a bundle would change identity simply by being downloaded and uploaded.
    """
    source = _write_tree(tmp_path / "bundle")
    stored = await storage.put_dir(source)

    target = tmp_path / "restored"
    await storage.extract_dir(stored.digest, target)
    again = await storage.put_dir(target)

    assert again.digest == stored.digest


async def test_get_bytes_returns_what_was_stored(storage: LocalFileStorage) -> None:
    stored = await storage.put_bytes(b"payload")
    assert await storage.get_bytes(stored.digest) == b"payload"


async def test_exists_and_missing(storage: LocalFileStorage) -> None:
    stored = await storage.put_bytes(b"payload")
    absent = f"sha256:{'0' * 64}"

    assert await storage.exists(stored.digest) is True
    assert await storage.exists(absent) is False
    with pytest.raises(FileNotFoundError):
        await storage.get_bytes(absent)


async def test_malformed_digest_is_rejected(storage: LocalFileStorage) -> None:
    with pytest.raises(ValueError):
        await storage.exists("md5:deadbeef")


async def test_iter_digests_lists_what_was_stored(storage: LocalFileStorage) -> None:
    stored = [await storage.put_bytes(f"blob {i}".encode()) for i in range(3)]

    listed = {digest async for digest in storage.iter_digests()}
    assert listed == {obj.digest for obj in stored}


async def test_url_for_is_a_file_url(storage: LocalFileStorage) -> None:
    stored = await storage.put_bytes(b"payload")
    assert (await storage.url_for(stored.digest)).startswith("file://")


# --- layers round-trip (ticket 005, SPEC 12 D23) ---------------------------


def _bundle(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text('version = "1.0"\n')
    (root / "world").mkdir()
    (root / "world" / "shared.bin").write_bytes(b"world payload" * 500)
    (root / "world" / "nested").mkdir()
    (root / "world" / "nested" / "deep.txt").write_text("deep\n")
    (root / "instruction.md").write_text("do the thing\n")
    return root


async def test_layered_store_round_trips_to_an_identical_archive(
    tmp_path: Path,
) -> None:
    """Materialising from per-file storage reproduces the archive byte for byte.

    This is the property that makes layers safe: what a buyer receives must not
    depend on whether we stored the bundle as a tarball or as blobs. Without it,
    001's determinism guarantee stops covering the thing we actually hand over.
    """
    store = LocalFileStorage(tmp_path / "blobs")
    source = _bundle(tmp_path / "bundle")
    before = LocalFileStorage.archive_dir(source)

    stored = await store.put_dir_layered(source)
    target = tmp_path / "materialised"
    await store.materialise_dir(stored.digest, target)

    assert LocalFileStorage.archive_dir(target) == before


async def test_archive_is_blind_to_hardlink_aliasing(tmp_path: Path) -> None:
    """Two trees with identical content pack identically, aliased or not.

    Before archive format v2 this was false: `gettarinfo` emits LNKTYPE for a
    repeat inode, so the bytes depended on the tree's aliasing structure rather
    than its content -- and a CAS materialiser, which creates no aliases, could
    never round-trip such a tree.
    """
    plain = _bundle(tmp_path / "plain")
    (plain / "world" / "copy.bin").write_bytes(b"world payload" * 500)

    linked = _bundle(tmp_path / "linked")
    os.link(linked / "world" / "shared.bin", linked / "world" / "copy.bin")

    assert LocalFileStorage.archive_dir(plain) == LocalFileStorage.archive_dir(linked)


async def test_shared_bytes_are_stored_once_across_bundles(tmp_path: Path) -> None:
    """The point of the whole ticket, asserted rather than believed.

    Ten bundles sharing one payload must not store it ten times. Measured on
    the real corpus this is 169.5 GB of logical content in 11.32 GB of store.
    """
    store = LocalFileStorage(tmp_path / "blobs")
    first = await store.put_dir_layered(_bundle(tmp_path / "b0"))
    later = [
        await store.put_dir_layered(_bundle(tmp_path / f"b{i}")) for i in range(1, 10)
    ]

    assert first.size_bytes > 0
    # Identical content, so every later bundle stores nothing new -- and gets
    # the same manifest digest, because the manifest is over content too.
    assert all(obj.size_bytes == 0 for obj in later)
    assert all(obj.digest == first.digest for obj in later)


async def test_layered_materialisation_cannot_mutate_a_cas_blob(
    tmp_path: Path,
) -> None:
    """A mutable workspace must never be hardlinked back into immutable CAS."""
    store = LocalFileStorage(tmp_path / "blobs")
    source = _bundle(tmp_path / "bundle")
    stored = await store.put_dir_layered(source)
    target = tmp_path / "materialised"
    await store.materialise_dir(stored.digest, target)

    manifest = await store.get_bytes(stored.digest)
    entries = json.loads(manifest)["entries"]
    instruction = next(entry for entry in entries if entry["path"] == "instruction.md")
    original = await store.get_bytes(instruction["digest"])

    (target / "instruction.md").write_text("mutated workspace\n")

    assert await store.get_bytes(instruction["digest"]) == original


async def test_layered_manifest_preserves_mode_when_equal_bytes_are_aliased(
    tmp_path: Path,
) -> None:
    """Permissions belong to paths, not to the deduplicated content blob."""
    store = LocalFileStorage(tmp_path / "blobs")
    source = tmp_path / "bundle"
    (source / "solution").mkdir(parents=True)
    (source / "instruction.md").write_bytes(b"same bytes\n")
    (source / "solution" / "solve.sh").write_bytes(b"same bytes\n")
    (source / "instruction.md").chmod(0o644)
    (source / "solution" / "solve.sh").chmod(0o755)

    stored = await store.put_dir_layered(source)
    target = tmp_path / "materialised"
    await store.materialise_dir(stored.digest, target)

    assert target.joinpath("instruction.md").stat().st_mode & 0o777 == 0o644
    assert target.joinpath("solution/solve.sh").stat().st_mode & 0o777 == 0o755


async def test_layered_materialisation_rejects_noncanonical_paths(
    tmp_path: Path,
) -> None:
    """A stored manifest is still untrusted input at materialisation time."""
    store = LocalFileStorage(tmp_path / "blobs")
    blob = await store.put_bytes(b"escape\n")
    manifest = json.dumps(
        {
            "version": 2,
            "entries": [{"path": "../escape", "digest": blob.digest, "size": 7}],
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    stored = await store.put_bytes(manifest)

    with pytest.raises(ValueError, match="path|unsafe|canonical"):
        await store.materialise_dir(stored.digest, tmp_path / "target")

    assert not (tmp_path / "escape").exists()


async def test_layered_materialisation_streams_blobs_instead_of_reading_them_whole(
    tmp_path: Path, monkeypatch
) -> None:
    """Real corpus blobs reach gigabytes; materialisation must keep memory flat."""
    store = LocalFileStorage(tmp_path / "blobs")
    stored = await store.put_dir_layered(_bundle(tmp_path / "bundle"))
    entries = json.loads(await store.get_bytes(stored.digest))["entries"]
    blob_paths = {
        store._path_for(entry["digest"]) for entry in entries if "digest" in entry
    }
    original = Path.read_bytes

    def bounded_read(path: Path) -> bytes:
        if path in blob_paths:
            raise AssertionError("materialisation read an entire content blob")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", bounded_read)
    target = tmp_path / "materialised"
    await store.materialise_dir(stored.digest, target)

    assert (target / "world/shared.bin").read_bytes() == b"world payload" * 500


async def test_all_exist_checks_every_local_object(storage: LocalFileStorage) -> None:
    """An empty set succeeds and a late missing digest fails."""
    first = await storage.put_bytes(b"first")
    last = await storage.put_bytes(b"last")

    assert await storage.all_exist([])
    assert await storage.all_exist([first.digest, last.digest])
    await storage.delete(last.digest)
    assert not await storage.all_exist([first.digest, last.digest])


async def test_all_exist_compares_stored_sizes_without_opening_objects(
    storage: LocalFileStorage,
) -> None:
    """Match each stored file size without reading its contents."""
    empty = (await storage.put_bytes(b"")).digest
    other = (await storage.put_bytes(b"four")).digest
    digests = [empty, other]
    expected = {empty: 0, other: 4}

    assert await storage.all_exist(digests, expected_sizes=expected)
    storage._path_for(other).write_bytes(b"")
    assert not await storage.all_exist(digests, expected_sizes=expected)
    await storage.delete(other)
    assert not await storage.all_exist(digests, expected_sizes=expected)


async def test_all_exist_rejects_a_directory_at_the_digest_path(
    storage: LocalFileStorage,
) -> None:
    """A digest path must resolve to a regular file."""
    digest = "sha256:" + "1" * 64
    storage._path_for(digest).mkdir(parents=True)

    assert not await storage.all_exist([digest])


async def test_get_prefix_surfaces_local_io_errors(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inaccessible object cannot look missing on an existence precheck."""
    digest = "sha256:" + "1" * 64
    target = storage._path_for(digest)
    real_open = Path.open
    real_exists = Path.exists

    def fail_open(path: Path, *args, **kwargs):
        """Fail only the digest file open."""
        if path == target:
            raise OSError(errno.EIO, "injected object read failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_open)
    monkeypatch.setattr(
        Path, "exists", lambda path: path != target and real_exists(path)
    )
    with pytest.raises(OSError) as raised:
        await storage.get_prefix(digest, 1024)
    assert raised.value.errno == errno.EIO


@pytest.mark.parametrize(
    ("error", "absent"),
    [
        (errno.EIO, False),
        (errno.EACCES, False),
        (errno.ENOENT, True),
        (errno.ENOTDIR, True),
    ],
)
async def test_all_exist_distinguishes_absence_from_stat_failure(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    error: int,
    absent: bool,
) -> None:
    """A filesystem error is evidence of absence only for missing paths."""
    digest = "sha256:" + "1" * 64
    target = storage._path_for(digest)
    real_stat = Path.stat
    real_is_file = Path.is_file

    def inject_stat(path: Path, *args, **kwargs):
        """Make only the checked object's stat fail."""
        if path == target:
            raise OSError(error, "injected object stat failure")
        return real_stat(path, *args, **kwargs)

    def modern_is_file(path: Path, *args, **kwargs) -> bool:
        """Model Python 3.14's false result for an inaccessible path."""
        return path != target and real_is_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", inject_stat)
    monkeypatch.setattr(Path, "is_file", modern_is_file)

    if absent:
        assert not await storage.all_exist([digest])
    else:
        with pytest.raises(OSError) as raised:
            await storage.all_exist([digest])
        assert raised.value.errno == error


@pytest.mark.parametrize(
    ("store", "copy", "rebuild"),
    [
        ("put_dir_layered", "_materialise_sync", "materialise_dir"),
        ("put_dir", "_extract_dir_sync", "extract_dir"),
    ],
)
async def test_a_cancelled_rebuild_waits_for_its_copy_thread(
    storage: LocalFileStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store: str,
    copy: str,
    rebuild: str,
) -> None:
    """A cancel reaches the caller only once the thread writing its folder stops,
    as on GCS, so the caller never cleans that folder up mid-copy."""
    stored = await getattr(storage, store)(_write_tree(tmp_path / "source"))
    real_copy = getattr(storage, copy)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def held_copy(*args: object) -> None:
        """The real copy, held until the test releases it."""
        started.set()
        release.wait(timeout=5)
        real_copy(*args)
        finished.set()

    monkeypatch.setattr(storage, copy, held_copy)
    pending = asyncio.create_task(
        getattr(storage, rebuild)(stored.digest, tmp_path / "out")
    )
    assert await asyncio.to_thread(started.wait, 5)
    pending.cancel()
    returned_early, _ = await asyncio.wait({pending}, timeout=0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not returned_early and finished.is_set()


async def test_bytes_read_counts_each_cas_payload_once_at_its_leaf_read(
    storage: LocalFileStorage, tmp_path: Path
) -> None:
    """The same read paths as GCS count the bytes they read, a composed read once."""
    payload = b"leading and trailing bytes"
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "a.txt").write_bytes(b"alpha")
    (tree / "sub" / "b.txt").write_bytes(b"bravo!")
    stored = await storage.put_bytes(payload)
    layered = await storage.put_dir_layered(tree)
    archive = await storage.put_dir(tree)
    manifest_size = await storage.stat(layered.digest)
    reads = [
        (storage.get_bytes(stored.digest), len(payload)),
        (storage.get_bytes(stored.digest), len(payload)),
        (storage.get_prefix(stored.digest, 7), 7),
        (asyncio.to_thread(storage.read_range, stored.digest, 3, 9), 7),
        (
            asyncio.to_thread(
                drain,
                storage.open_reader(
                    stored.digest, expected_size=len(payload), chunk_bytes=5
                ),
            ),
            len(payload),
        ),
        (storage.materialise_dir(layered.digest, tmp_path / "m"), manifest_size + 11),
        (storage.extract_dir(archive.digest, tmp_path / "x"), archive.size_bytes),
    ]

    assert storage.bytes_read == 0
    for read, size in reads:
        before = storage.bytes_read
        await read
        assert storage.bytes_read - before == size


async def test_bytes_read_leaves_staged_upload_reads_out(
    storage: LocalFileStorage,
) -> None:
    """Reading back a staged upload is not a CAS read, so the counter stays zero."""
    data = b"staged bytes\n"
    await storage.put_staged("s1-0", io.BytesIO(data), size=len(data))

    with storage.open_staged("s1-0").stream as stream:
        assert stream.read() == data

    assert storage.bytes_read == 0


async def test_bytes_read_sums_concurrent_reads_exactly(
    storage: LocalFileStorage,
) -> None:
    """Reads finish on worker threads and the loop at once; none is lost."""
    payload = bytes(range(256)) * 4
    stored = await storage.put_bytes(payload)

    def ranges() -> None:
        """Read the object one byte at a time from a worker thread."""
        for offset in range(len(payload)):
            storage.read_range(stored.digest, offset, offset)

    await asyncio.gather(
        *(asyncio.to_thread(ranges) for _ in range(4)),
        *(storage.get_bytes(stored.digest) for _ in range(8)),
    )

    assert storage.bytes_read == 12 * len(payload)


async def test_bytes_read_counts_a_read_whose_caller_was_cancelled(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As in the GCS adapter, a cancel while the read thread runs propagates, and the
    bytes that thread then reads still count."""
    stored = await storage.put_bytes(b"cancelled but read")
    started, release, counted = threading.Event(), threading.Event(), threading.Event()
    read_bytes, count = Path.read_bytes, storage._count_read

    def blocked(path: Path) -> bytes:
        """Hold the read until its caller has been cancelled."""
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("read was never released")
        return read_bytes(path)

    def counting(received: int) -> None:
        """Count as the adapter does, then say so."""
        count(received)
        counted.set()

    monkeypatch.setattr(Path, "read_bytes", blocked)
    monkeypatch.setattr(storage, "_count_read", counting)
    pending = asyncio.create_task(storage.get_bytes(stored.digest))
    assert await asyncio.to_thread(started.wait, 5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    release.set()

    assert await asyncio.to_thread(counted.wait, 5)
    assert storage.bytes_read == len(b"cancelled but read")


async def test_concurrent_layer_writers_count_one_new_file(
    tmp_path: Path, storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two writers can each see the same file missing before either publishes it."""
    root = tmp_path / "task"
    root.mkdir()
    payload = b"one file"
    (root / "task.toml").write_bytes(payload)
    target = storage._path_for(storage.digest_of(payload))
    exists = Path.exists
    ready = threading.Barrier(2, timeout=0.8)

    def align(path: Path) -> bool:
        """Let both calls see the initial miss."""
        present = exists(path)
        if path == target and not present:
            ready.wait()
        return present

    monkeypatch.setattr(Path, "exists", align)
    results = await asyncio.gather(*(storage.put_dir_layered(root) for _ in range(2)))
    assert sorted(row.size_bytes for row in results) == [0, len(payload)]
    assert target.read_bytes() == payload


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_surviving_writer_counts_a_shared_local_upload(
    storage, monkeypatch, cancel_first
):
    """A full-size or cancelled first writer leaves creation credit available."""
    payload = b"one local blob"
    write = storage._put_bytes_sync
    create = storage._uploads.create
    linked, release = threading.Event(), threading.Event()
    joined = asyncio.Event()

    async def observe(*args, **kwargs):
        """Signal when the follower joins after computing its digest."""
        if linked.is_set():
            joined.set()
        return await create(*args, **kwargs)

    def hold(*args, **kwargs):
        """Keep the original writer in flight until the second caller joins."""
        result = write(*args, **kwargs)
        if not linked.is_set():
            linked.set()
            assert release.wait(0.8)
        return result

    monkeypatch.setattr(storage, "_put_bytes_sync", hold)
    monkeypatch.setattr(storage._uploads, "create", observe)
    first = asyncio.create_task(
        storage.put_bytes(payload, content_type="text/plain", newly_stored=cancel_first)
    )
    try:
        assert await asyncio.to_thread(linked.wait, 0.8)
        second = asyncio.create_task(storage.put_bytes(payload, newly_stored=True))
        await asyncio.wait_for(joined.wait(), 0.8)
        if cancel_first:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
    finally:
        release.set()
    if not cancel_first:
        regular = await first
        assert (regular.size_bytes, regular.content_type) == (
            len(payload),
            "text/plain",
        )
    counted = await second
    assert (counted.size_bytes, counted.content_type) == (len(payload), None)
    assert (await storage.put_bytes(payload, newly_stored=True)).size_bytes == 0
