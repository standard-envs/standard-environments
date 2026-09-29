"""The local bundle cache is bounded: least recently used first, active kept."""

from __future__ import annotations

import os
from pathlib import Path

from ge_core.bundle import bundle_path, evict_bundles


def _bundle(root: Path, seed: str, size: int, used: int) -> str:
    digest = "sha256:" + seed * 64
    target = bundle_path(root, digest)
    (target / "environment").mkdir(parents=True)
    (target / "environment" / "world.bin").write_bytes(b"x" * size)
    os.utime(target, ns=(used, used))
    return digest


def test_evicts_least_recently_used_past_the_cap_but_never_a_protected_one(
    tmp_path: Path,
) -> None:
    oldest = _bundle(tmp_path, "a", 400, used=1_000)
    active = _bundle(tmp_path, "b", 400, used=2_000)
    newest = _bundle(tmp_path, "c", 400, used=3_000)
    (tmp_path / "trial-artifacts").mkdir()
    (tmp_path / "trial-artifacts" / "big.bin").write_bytes(b"y" * 4_000)

    evicted = evict_bundles(tmp_path, protected={active}, max_bytes=500, max_files=10)

    assert evicted == [oldest, newest]
    assert not bundle_path(tmp_path, oldest).exists()
    assert bundle_path(tmp_path, active).is_dir()
    assert (tmp_path / "trial-artifacts" / "big.bin").exists()


def test_a_cache_within_both_caps_is_left_alone(tmp_path: Path) -> None:
    kept = _bundle(tmp_path, "d", 100, used=1_000)

    assert evict_bundles(tmp_path, protected=set(), max_bytes=100, max_files=1) == []
    assert bundle_path(tmp_path, kept).is_dir()
    assert evict_bundles(tmp_path, protected=set(), max_bytes=100, max_files=0) == [
        kept
    ]


async def test_a_cache_hit_counts_as_a_use(tmp_path: Path) -> None:
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import materialise_bundle

    source = tmp_path / "source"
    source.mkdir()
    (source / "task.toml").write_text('[task]\nname = "a/b"\n')
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(source)).digest
    target = await materialise_bundle(storage, digest, tmp_path / "bundles")
    os.utime(target, ns=(1_000, 1_000))

    assert await materialise_bundle(storage, digest, tmp_path / "bundles") == target
    assert target.stat().st_mtime_ns > 1_000
