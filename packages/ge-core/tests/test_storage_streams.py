"""SN-U1: verified streaming reads and file-free streaming writes on every adapter."""

from __future__ import annotations

import asyncio
import io
import os
import threading
import tracemalloc
from pathlib import Path

import pytest
from gcs_test_support import (
    FakeBucket,
    FakeStorageClient,
    gcs_storage,
    google_exception,
    key_for,
)

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import (
    UPLOAD_CHUNK_BYTES,
    CorruptObject,
    validate_upload_chunk,
)

MIB = 1024 * 1024


@pytest.fixture(params=["local", "gcs"])
def storage_case(request) -> str:
    """Each test runs on the local store and on the GCS adapter."""
    return request.param


def _storage(case: str, tmp_path: Path) -> tuple[ObjectStorage, FakeBucket | None]:
    """The store for *case*, and the fake bucket behind it for GCS."""
    if case == "local":
        return LocalFileStorage(tmp_path / "local-cas"), None
    client = FakeStorageClient()
    bucket = client.bucket("sn-u1")
    bucket.precondition_error = google_exception("PreconditionFailed", "exists")
    return gcs_storage(client, bucket.name), bucket


def _payload(size: int) -> bytes:
    """*size* bytes of repeating random data."""
    return (os.urandom(4096) * (size // 4096 + 1))[:size]


def _read_all(reader: io.RawIOBase | io.BufferedIOBase) -> bytes:
    """Everything *reader* yields, read a MiB at a time."""
    parts = []
    while chunk := reader.read(MIB):
        parts.append(chunk)
    return b"".join(parts)


async def test_open_reader_streams_identical_bytes(
    storage_case: str, tmp_path: Path
) -> None:
    """A streamed write reads back byte for byte."""
    storage, _bucket = _storage(storage_case, tmp_path)
    data = _payload(3 * MIB + 17)
    stored = await storage.put_stream(io.BytesIO(data), size=len(data))
    assert stored.digest == digest_bytes(data)
    reader = storage.open_reader(stored.digest, expected_size=len(data))
    assert _read_all(reader) == data


async def test_open_reader_refuses_altered_bytes_at_end_of_stream(
    tmp_path: Path,
) -> None:
    """Altered bytes raise CorruptObject when the stream ends."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(3 * MIB - 1) + b"\x00"
    digest = digest_bytes(data)
    bucket.put_digest(digest, data[:-1] + bytes([data[-1] ^ 1]))
    reader = storage.open_reader(digest, expected_size=len(data))
    with pytest.raises(CorruptObject):
        _read_all(reader)


async def test_open_reader_refuses_a_short_object(tmp_path: Path) -> None:
    """An object shorter than recorded raises CorruptObject."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(2 * MIB)
    digest = digest_bytes(data)
    bucket.put_digest(digest, data[:MIB])
    reader = storage.open_reader(digest, expected_size=len(data))
    with pytest.raises(CorruptObject):
        _read_all(reader)


async def test_put_stream_publishes_through_a_deleted_staging_object(
    tmp_path: Path,
) -> None:
    """A large stream is staged, copied to its digest, and the staging deleted."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(20 * MIB)
    stored = await storage.put_stream(io.BytesIO(data), size=len(data))
    assert stored.digest == digest_bytes(data)
    assert bucket.bytes_for(stored.digest) == data
    staged = [call["key"] for call in bucket.upload_calls]
    assert len(staged) == 1 and staged[0].startswith("staging/")
    assert staged[0] not in bucket.objects
    assert [call["target"] for call in bucket.rewrite_calls] == [key_for(stored.digest)]
    assert bucket.max_upload_read <= UPLOAD_CHUNK_BYTES


async def test_put_stream_of_a_present_object_settles_and_still_cleans_up(
    tmp_path: Path,
) -> None:
    """A stream of a stored object copies nothing and leaves no staging object."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(4 * MIB)
    bucket.put_digest(digest_bytes(data), data)
    stored = await storage.put_stream(io.BytesIO(data), size=len(data))
    assert stored.digest == digest_bytes(data)
    assert bucket.rewrite_calls == []
    assert not [name for name in bucket.objects if name.startswith("staging/")]


async def test_put_stream_refuses_a_stream_of_the_wrong_length(
    storage_case: str, tmp_path: Path
) -> None:
    """A stream longer or shorter than declared is refused and cleaned up."""
    storage, bucket = _storage(storage_case, tmp_path)
    data = _payload(3 * MIB)
    with pytest.raises((CorruptObject, ValueError)):
        await storage.put_stream(io.BytesIO(data), size=len(data) + 5)
    if bucket is not None:
        assert not [name for name in bucket.objects if name.startswith("staging/")]


async def test_a_small_stream_is_one_ordinary_put(tmp_path: Path) -> None:
    """A stream under the small-object size is one ordinary upload."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(MIB)
    stored = await storage.put_stream(io.BytesIO(data), size=len(data))
    assert [call["key"] for call in bucket.upload_calls] == [key_for(stored.digest)]
    assert bucket.rewrite_calls == []


async def test_a_small_object_copies_from_one_store_to_another(
    storage_case: str, tmp_path: Path
) -> None:
    """A verifying reader yields one chunk per read; a put under the small-object
    size still takes the whole object from it, as `storage_sync` does."""
    source = LocalFileStorage(tmp_path / "source")
    target, _bucket = _storage(storage_case, tmp_path)
    data = _payload(MIB + MIB // 2)
    stored = await source.put_bytes(data)

    reader = source.open_reader(stored.digest, expected_size=len(data))
    copied = await target.put_stream(reader, size=len(data))

    assert copied.digest == stored.digest


async def test_every_upload_blob_carries_the_chunk_size(tmp_path: Path) -> None:
    """Every resumable upload uses the configured chunk size."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    await storage.put_bytes(b"small")
    big = _payload(9 * MIB)
    await storage.put_stream(io.BytesIO(big), size=len(big))
    assert {call["chunk_size"] for call in bucket.upload_calls} == {UPLOAD_CHUNK_BYTES}


def test_a_chunk_size_google_refuses_is_rejected_at_load() -> None:
    """A chunk size GCS refuses fails when the adapter is built."""
    with pytest.raises(ValueError, match="256 KiB"):
        validate_upload_chunk(1_000_000)
    client = FakeStorageClient()
    module = __import__("ge_core.adapters.gcs_storage", fromlist=["GcsStorage"])
    with pytest.raises(ValueError, match="256 KiB"):
        module.GcsStorage("b", project="p", client=client, upload_chunk_bytes=1_000_000)


async def test_a_put_after_another_process_deleted_the_object_uploads_again(
    tmp_path: Path,
) -> None:
    """Two adapters over one bucket: a deletion by one is never hidden from the
    other by a remembered "already present" (red before SN-U1)."""
    client = FakeStorageClient()
    bucket = client.bucket("sn-u1-shared")
    bucket.precondition_error = google_exception("PreconditionFailed", "exists")
    first = gcs_storage(client, bucket.name)
    second = gcs_storage(client, bucket.name)
    stored = await first.put_bytes(b"shared object")
    assert await second.delete(stored.digest)
    await first.put_bytes(b"shared object")
    assert key_for(stored.digest) in bucket.objects


async def test_put_stream_holds_one_chunk_not_the_object(tmp_path: Path) -> None:
    """A 64 MiB stream is stored holding about one chunk in memory."""
    storage = LocalFileStorage(tmp_path / "cas")
    size = 64 * MIB

    class Source(io.RawIOBase):
        """An endless-looking 64 MiB source of x bytes."""

        def __init__(self) -> None:
            """Start with *size* bytes left."""
            self.left = size

        def readable(self) -> bool:
            """This source only reads."""
            return True

        def readinto(self, target) -> int:  # type: ignore[no-untyped-def]
            """Fill *target* with x bytes until none are left."""
            count = min(len(target), self.left)
            target[:count] = b"x" * count
            self.left -= count
            return count

    tracemalloc.start()
    try:
        await storage.put_stream(Source(), size=size)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 12 * MIB


def test_storage_settings_refuse_a_chunk_size_google_rejects() -> None:
    """StorageSettings refuses a chunk size GCS refuses."""
    from pydantic import ValidationError

    from ge_core.config import StorageSettings

    assert StorageSettings().upload_chunk_bytes == UPLOAD_CHUNK_BYTES
    with pytest.raises(ValidationError, match="256 KiB"):
        StorageSettings(upload_chunk_bytes=1_000_000)


async def test_put_stream_deletes_its_staging_version_by_generation(
    tmp_path: Path,
) -> None:
    """In a versioned bucket a plain delete keeps a noncurrent copy forever."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(3 * MIB)
    await storage.put_stream(io.BytesIO(data), size=len(data))
    deletes = [
        kwargs for operation, kwargs in bucket.remote_calls if operation == "delete"
    ]
    assert deletes and all(kwargs.get("generation") for kwargs in deletes)


async def test_sweep_staging_removes_only_stale_staging_objects(
    tmp_path: Path,
) -> None:
    """Sweep staging removes only stale staging objects."""
    from datetime import timedelta

    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    bucket._store("staging/old", b"left by a crash", None)
    bucket.objects["staging/old"].created_at -= 3 * 24 * 3600
    bucket._store("staging/fresh", b"in flight", None)
    kept = await storage.put_bytes(b"real object")

    assert await storage.sweep_staging(older_than=timedelta(days=1)) == 1
    assert "staging/old" not in bucket.objects
    assert "staging/fresh" in bucket.objects
    assert key_for(kept.digest) in bucket.objects
    deletes = [
        kwargs for operation, kwargs in bucket.remote_calls if operation == "delete"
    ]
    assert deletes and all(kwargs.get("generation") for kwargs in deletes)


async def test_a_refused_staging_delete_keeps_the_published_upload(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A store that may not delete staging (403) still serves the digest key it
    published; the staging copy is left for the sweep and the refusal is logged."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    bucket.failures["delete"] = [google_exception("Forbidden", "no delete")]
    data = _payload(3 * MIB)

    stored = await storage.put_stream(io.BytesIO(data), size=len(data))

    assert bucket.bytes_for(stored.digest) == data
    staged = [call["key"] for call in bucket.upload_calls]
    assert staged[0] in bucket.objects
    assert "delete refused" in caplog.text


async def test_sweep_staging_reports_a_refused_delete(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused delete is counted out and logged, and the sweep goes on."""
    from datetime import timedelta

    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    for name in ("staging/a", "staging/b"):
        bucket._store(name, b"left by a crash", None)
        bucket.objects[name].created_at -= 3 * 24 * 3600
    bucket.failures["delete"] = [google_exception("Forbidden", "no delete")]

    assert await storage.sweep_staging(older_than=timedelta(days=1)) == 1
    assert len([name for name in bucket.objects if name.startswith("staging/")]) == 1
    assert "left 1 stale staging objects" in caplog.text


async def test_sweep_staging_warns_of_no_refusal_when_an_object_is_already_gone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An object another sweep removed first is not a refusal, so no warning."""
    from datetime import timedelta

    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    bucket._store("staging/a", b"left by a crash", None)
    bucket.objects["staging/a"].created_at -= 3 * 24 * 3600
    bucket.failures["delete"] = [google_exception("NotFound", "already gone")]

    assert await storage.sweep_staging(older_than=timedelta(days=1)) == 0
    assert "stale staging objects" not in caplog.text


async def test_a_staged_upload_written_again_after_it_was_read_is_never_published(
    storage_case: str, tmp_path: Path
) -> None:
    """The client can write its staging object until the session ends, so publish
    copies the version that was read back and refuses when that one is gone."""
    storage, _ = _storage(storage_case, tmp_path)
    good, bad = b"verified bytes", b"swapped bytes!"
    digest = digest_bytes(good)
    await storage.put_staged("s1-0", io.BytesIO(good), size=len(good))
    read = storage.open_staged("s1-0")
    with read.stream as stream:
        assert stream.read() == good

    await storage.put_staged("s1-0", io.BytesIO(bad), size=len(bad))
    with pytest.raises(CorruptObject, match="changed after it was read"):
        await storage.publish_staged(
            "s1-0", version=read.version, digest=digest, size=len(good), md5=""
        )
    # Dropping the version that was read leaves the newer one, and nothing published.
    await storage.drop_staged("s1-0", version=read.version)

    assert not await storage.exists(digest)
    with storage.open_staged("s1-0").stream as stream:
        assert stream.read() == bad


async def test_a_staged_read_started_before_a_rewrite_never_mixes_the_two(
    storage_case: str, tmp_path: Path
) -> None:
    """A read under way keeps to the version it opened: the old bytes on a local
    store, and not found on GCS, which drops a replaced generation."""
    storage, _ = _storage(storage_case, tmp_path)
    await storage.put_staged("s1-0", io.BytesIO(b"first"), size=5)
    read = storage.open_staged("s1-0")

    await storage.put_staged("s1-0", io.BytesIO(b"other"), size=5)

    with read.stream as stream:
        if storage_case == "local":
            assert stream.read() == b"first"
        else:
            with pytest.raises(FileNotFoundError):
                stream.read()


async def test_clearing_a_staging_prefix_deletes_only_the_files_named_from_it(
    storage_case: str, tmp_path: Path
) -> None:
    """An upload that ends unfinished takes its staged files with it, and no other
    upload's: a prefix that only begins another name the same way is not that name."""
    storage, _ = _storage(storage_case, tmp_path)
    for name in ("s1-0", "s1-1", "s10-0"):
        await storage.put_staged(name, io.BytesIO(b"bytes"), size=5)

    await storage.clear_staged("s1-")
    await storage.clear_staged("s1-")

    for name in ("s1-0", "s1-1"):
        with pytest.raises(FileNotFoundError):
            storage.open_staged(name)
    with storage.open_staged("s10-0").stream as stream:
        assert stream.read() == b"bytes"
    with pytest.raises(ValueError, match="letters, digits and dashes"):
        await storage.clear_staged("../sha256/")


async def test_a_refused_staging_listing_or_delete_leaves_the_files_for_the_sweep(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A store that may not list or delete staging (403) fails no caller: the
    refusal is logged and the staged file stays where the sweep finds it."""
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    await storage.put_staged("s1-0", io.BytesIO(b"bytes"), size=5)
    before = len(bucket.remote_calls)

    bucket.list_page_failures[None] = [google_exception("Forbidden", "no list")]
    await storage.clear_staged("s1-")
    bucket.failures["delete"] = [google_exception("Forbidden", "no delete")]
    await storage.clear_staged("s1-")

    assert "staging/uploads/s1-0" in bucket.objects
    assert "listing refused" in caplog.text and "delete refused" in caplog.text
    # Each delete names the listed generation, so a versioned bucket keeps no copy.
    deletes = [
        kwargs
        for operation, kwargs in bucket.remote_calls[before:]
        if operation == "delete"
    ]
    assert deletes and all(kwargs.get("generation") for kwargs in deletes)


async def test_local_sweep_staging_removes_stale_temp_files(tmp_path: Path) -> None:
    """Local sweep staging removes stale temp files."""
    from datetime import timedelta

    storage = LocalFileStorage(tmp_path / "cas")
    staging = tmp_path / "cas" / "tmp"
    staging.mkdir(parents=True)
    old, fresh = staging / "old.tmp", staging / "fresh.tmp"
    old.write_bytes(b"x")
    fresh.write_bytes(b"y")
    stale = old.stat().st_mtime - 3 * 24 * 3600
    os.utime(old, (stale, stale))

    assert await storage.sweep_staging(older_than=timedelta(days=1)) == 1
    assert not old.exists() and fresh.exists()


def test_read_exactly_gathers_a_raw_reader_that_returns_one_chunk_per_read() -> None:
    """A verifying reader hands back one fetched chunk per `read`; reading the
    declared size must keep reading, not take the first chunk as the object."""
    import hashlib

    from ge_core.storage_stream import VerifyingReader, read_exactly

    data = bytes(range(256)) * 20
    reader = VerifyingReader(
        lambda start, end: data[start : end + 1],
        digest=f"sha256:{hashlib.sha256(data).hexdigest()}",
        size=len(data),
        chunk_bytes=1000,
    )

    assert read_exactly(reader, len(data)) == data


async def test_stored_chunks_opens_the_blocking_reader_off_the_event_loop() -> None:
    """Review (PR 950): `open_reader` is blocking per the port, so `stored_chunks` opens
    it in a worker thread, not on the loop that serves requests."""
    import threading

    from ge_core.storage_stream import stored_chunks

    loop_thread = threading.get_ident()
    opened_on: list[int] = []

    class Storage:
        """Records the thread `open_reader` runs on."""

        def open_reader(self, digest: str, *, expected_size: int) -> io.BytesIO:
            """A reader over fixed bytes, noting the calling thread."""
            opened_on.append(threading.get_ident())
            return io.BytesIO(b"abc")

    chunks = [c async for c in stored_chunks(Storage(), "sha256:" + "0" * 64, 3)]  # type: ignore[arg-type]
    assert b"".join(chunks) == b"abc"
    assert opened_on and opened_on[0] != loop_thread


async def test_blocking_pool_runs_two_hundred_stream_reads_at_once() -> None:
    """Stream reads run on the shared blocking pool, which admits 200 at once."""
    from ge_core.storage_stream import run_blocking

    calls = 200
    arrived = threading.Barrier(calls, timeout=5)
    await asyncio.gather(*(run_blocking(arrived.wait) for _ in range(calls)))


def test_every_adapter_shares_one_blocking_pool() -> None:
    """Adapters made per manifest add no idle threads of their own."""
    from ge_core.storage_stream import blocking_pool

    first, second = gcs_storage(FakeStorageClient()), gcs_storage(FakeStorageClient())

    assert not hasattr(first, "_executor") and not hasattr(second, "_executor")
    assert blocking_pool() is blocking_pool()


@pytest.mark.parametrize(
    "name", ["run_blocking_to_completion", "run_pooled_to_completion"]
)
async def test_a_second_cancel_still_waits_for_the_blocking_call(name: str) -> None:
    """Callers close what the call uses, so no cancel may return before it ends."""
    from ge_core import storage_stream

    running, release = threading.Event(), threading.Event()
    finished: list[bool] = []

    def operation() -> None:
        """Hold the worker thread until the test lets it end."""
        running.set()
        assert release.wait(timeout=10)
        finished.append(True)

    task = asyncio.create_task(getattr(storage_stream, name)(operation))
    try:
        assert await asyncio.to_thread(running.wait, 5)
        for _ in range(2):
            task.cancel()
            done, _pending = await asyncio.wait({task}, timeout=0.2)
            assert not done, "returned while the blocking call was still running"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished == [True]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
