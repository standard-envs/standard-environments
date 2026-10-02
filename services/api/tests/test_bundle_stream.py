"""SN-U5: a `.tar.gz` upload is stored as it streams, refusing what it cannot store."""

from __future__ import annotations

import io
import os
import tarfile
import tracemalloc
from pathlib import Path

import pytest

from ge_api.services.bundle_stream import UploadRefused, store_streamed_bundle
from ge_api.testing import write_bundle
from ge_core.adapters.local_storage import LocalFileStorage

MIB = 1024 * 1024


async def _chunks(data: bytes, size: int = 64 * 1024):
    for start in range(0, len(data), size):
        yield data[start : start + size]


async def _file_chunks(path: Path, size: int = MIB):
    with path.open("rb") as handle:
        while chunk := handle.read(size):
            yield chunk


def _archive(build) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        build(tar)
    return raw.getvalue()


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


async def test_a_hard_link_member_is_refused_by_name(tmp_path) -> None:
    def build(tar: tarfile.TarFile) -> None:
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        link = tarfile.TarInfo("tests/alias.sh")
        link.type = tarfile.LNKTYPE
        link.linkname = "task.toml"
        tar.addfile(link)

    with pytest.raises(UploadRefused, match="tests/alias.sh"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


@pytest.mark.parametrize("name", ["/etc/passwd", "../escape.txt", "a/../../b"])
async def test_a_member_outside_the_bundle_is_refused(tmp_path, name) -> None:
    def build(tar: tarfile.TarFile) -> None:
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        _add_bytes(tar, name, b"x")

    with pytest.raises(UploadRefused, match="unsafe path"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


async def test_an_upload_past_the_unpacked_cap_stops_before_storing_it(
    tmp_path,
) -> None:
    def build(tar: tarfile.TarFile) -> None:
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        _add_bytes(tar, "environment/big.bin", b"\0" * (3 * MIB))

    storage = LocalFileStorage(tmp_path / "cas")
    with pytest.raises(UploadRefused, match="unpacks past"):
        await store_streamed_bundle(
            storage, _chunks(_archive(build)), max_unpacked=2 * MIB
        )
    stored = [digest async for digest in storage.iter_digests()]
    assert len(stored) == 1  # task.toml only; the over-cap member never landed


async def test_a_large_world_streams_in_bounded_memory(tmp_path) -> None:
    root = write_bundle(tmp_path / "t", name="apex-agents/big")
    world = root / "environment/filesystem/meeting.mp4"
    world.parent.mkdir(parents=True)
    with world.open("wb") as handle:
        for _ in range(40):
            handle.write(os.urandom(MIB))
    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tar:
        tar.add(root, arcname=".")
    storage = LocalFileStorage(tmp_path / "cas")
    expected = await LocalFileStorage(tmp_path / "expected").put_dir_layered(root)

    tracemalloc.start()
    try:
        streamed = await store_streamed_bundle(storage, _file_chunks(archive))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert streamed.manifest.digest == expected.digest
    assert peak < 24 * MIB
