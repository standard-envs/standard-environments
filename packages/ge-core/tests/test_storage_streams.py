"""SN-U1: verified streaming reads and file-free streaming writes on every adapter."""

from __future__ import annotations

import io
import os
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
    return request.param


def _storage(case: str, tmp_path: Path) -> tuple[ObjectStorage, FakeBucket | None]:
    if case == "local":
        return LocalFileStorage(tmp_path / "local-cas"), None
    client = FakeStorageClient()
    bucket = client.bucket("sn-u1")
    bucket.precondition_error = google_exception("PreconditionFailed", "exists")
    return gcs_storage(client, bucket.name), bucket


def _payload(size: int) -> bytes:
    return (os.urandom(4096) * (size // 4096 + 1))[:size]


def _read_all(reader: io.RawIOBase | io.BufferedIOBase) -> bytes:
    parts = []
    while chunk := reader.read(MIB):
        parts.append(chunk)
    return b"".join(parts)


async def test_open_reader_streams_identical_bytes(
    storage_case: str, tmp_path: Path
) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    data = _payload(3 * MIB + 17)
    stored = await storage.put_stream(io.BytesIO(data), size=len(data))
    assert stored.digest == digest_bytes(data)
    reader = storage.open_reader(stored.digest, expected_size=len(data))
    assert _read_all(reader) == data


async def test_open_reader_refuses_altered_bytes_at_end_of_stream(
    tmp_path: Path,
) -> None:
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(3 * MIB)
    digest = digest_bytes(data)
    bucket.put_digest(digest, data[:-1] + b"\x00")
    reader = storage.open_reader(digest, expected_size=len(data))
    with pytest.raises(CorruptObject):
        _read_all(reader)


async def test_open_reader_refuses_a_short_object(tmp_path: Path) -> None:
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
    storage, bucket = _storage(storage_case, tmp_path)
    data = _payload(3 * MIB)
    with pytest.raises((CorruptObject, ValueError)):
        await storage.put_stream(io.BytesIO(data), size=len(data) + 5)
    if bucket is not None:
        assert not [name for name in bucket.objects if name.startswith("staging/")]


async def test_a_small_stream_is_one_ordinary_put(tmp_path: Path) -> None:
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    data = _payload(MIB)
    stored = await storage.put_stream(io.BytesIO(data), size=len(data))
    assert [call["key"] for call in bucket.upload_calls] == [key_for(stored.digest)]
    assert bucket.rewrite_calls == []


async def test_every_upload_blob_carries_the_chunk_size(tmp_path: Path) -> None:
    storage, bucket = _storage("gcs", tmp_path)
    assert bucket is not None
    await storage.put_bytes(b"small")
    big = _payload(9 * MIB)
    await storage.put_stream(io.BytesIO(big), size=len(big))
    assert {call["chunk_size"] for call in bucket.upload_calls} == {UPLOAD_CHUNK_BYTES}


def test_a_chunk_size_google_refuses_is_rejected_at_load() -> None:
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
    storage = LocalFileStorage(tmp_path / "cas")
    size = 64 * MIB

    class Source(io.RawIOBase):
        def __init__(self) -> None:
            self.left = size

        def readable(self) -> bool:
            return True

        def readinto(self, target) -> int:  # type: ignore[no-untyped-def]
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
    from pydantic import ValidationError

    from ge_core.config import StorageSettings

    assert StorageSettings().upload_chunk_bytes == UPLOAD_CHUNK_BYTES
    with pytest.raises(ValidationError, match="256 KiB"):
        StorageSettings(upload_chunk_bytes=1_000_000)
