"""Content addressing has to be real, or dedup and reproducibility are fiction."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.ports.storage import ObjectStorage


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


async def test_digest_is_a_real_sha256(storage: LocalFileStorage) -> None:
    data = b"harbor bundle bytes"
    stored = await storage.put_bytes(data)

    assert stored.digest == f"sha256:{hashlib.sha256(data).hexdigest()}"
    assert stored.size_bytes == len(data)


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
    assert storage.url_for(stored.digest).startswith("file://")
