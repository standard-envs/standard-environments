"""Read synthetic Search v2 generations from a local CAS."""

from __future__ import annotations

import asyncio
import gzip
import shutil
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import tantivy
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.search_v2_build import SearchV2Manifest, store_search_v2_snapshot
from ge_api.services.search_v2_projection import (
    BenchmarkMembershipEdge,
    BenchmarkSearchDoc,
    SearchV2Snapshot,
    TaskSearchDoc,
    VisibilityScope,
)
from ge_api.services.search_v2_reader import SearchV2Holder, SearchV2Unavailable
from ge_api.services.search_v2_revisions import SearchV2Revisions
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.storage_stream import SMALL_OBJECT_BYTES, CorruptObject, TooLarge

type Pair = tuple[LocalFileStorage, SearchV2Manifest, str, str]


@pytest.fixture(scope="module")
async def published(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, SearchV2Manifest, str, str]:
    """Build two generations once with the production Tantivy writer."""
    root = tmp_path_factory.mktemp("published")
    cas = root / "cas"
    storage = LocalFileStorage(cas)
    async with asyncio.timeout(5):
        (manifest, first), (_, second) = await asyncio.gather(
            _publish(storage, root, 7, count=1),
            _publish(storage, root, 8, count=2),
        )
    return cas, manifest, first, second


@pytest.fixture
def pair(tmp_path: Path, published: tuple[Path, SearchV2Manifest, str, str]) -> Pair:
    """Give each test its own copy so corrupting a manifest stays local."""
    cas, manifest, first, second = published
    storage = LocalFileStorage(shutil.copytree(cas, tmp_path / "cas"))
    return storage, manifest, first, second


async def _publish(
    storage: LocalFileStorage, root: Path, content: int, count: int
) -> tuple[SearchV2Manifest, str]:
    """Write a new benchmark with distinct member versions."""
    benchmark = BenchmarkSearchDoc(
        dataset_id=uuid4(),
        name="studio/letters",
        organization="studio",
        basename="letters",
        title="Letters",
        description=None,
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=0,
        visibility_scope=VisibilityScope.PUBLIC_BENCHMARK,
    )
    tasks = tuple(
        TaskSearchDoc(
            task_id=uuid4(),
            digest=f"sha256:{i:064x}",
            name=f"letter-{i}",
            title=f"Letter {i}",
            is_superseded=False,
            visibility_scope=VisibilityScope.PUBLIC_BENCHMARK,
            organization="studio",
        )
        for i in range(count)
    )
    edges = tuple(
        BenchmarkMembershipEdge(benchmark.dataset_id, *task.key, ordinal=i)
        for i, task in enumerate(tasks)
    )
    return await store_search_v2_snapshot(
        SearchV2Snapshot((benchmark,), tasks, edges),
        SearchV2Revisions(content, 3),
        storage,
        root / "build",
    )


@pytest.mark.timeout(5)
async def test_swap_retains_both_indexes_until_last_release(
    pair: Pair, tmp_path: Path
) -> None:
    """Swapping under two readers must leave the old pair usable until both exit."""
    storage, _, first, second = pair
    holder = SearchV2Holder(storage, tmp_path / "reader")
    await holder.load(first)
    async with holder.acquire() as old:
        async with holder.acquire() as other:
            assert old is other
            await holder.load(second)
            assert old.path.is_dir()
            async with holder.acquire() as new:
                assert new.manifest_digest == second
                assert new.benchmark.searcher().num_docs == 1
                assert new.task.searcher().num_docs == 2
        assert tantivy.Index.open(str(old.path / "task")).searcher().num_docs == 1
        assert (old.path / "benchmark").is_dir()
    assert not old.path.exists()
    assert new.path.is_dir()
    await holder.close()
    assert not new.path.exists()


async def _manifest(
    storage: LocalFileStorage, manifest: SearchV2Manifest, **changes: object
) -> str:
    """Store a second manifest without needing to rewrite the indexes."""
    data = manifest.model_copy(update=changes).model_dump_json().encode()
    return (await storage.put_bytes(data, content_type="application/json")).digest


@pytest.mark.timeout(5)
async def test_shutdown_retires_the_active_pair(pair: Pair, tmp_path: Path) -> None:
    """A shutdown stops new searches and leaves the running one alone."""
    storage, _, digest, _ = pair
    holder = SearchV2Holder(storage, tmp_path / "reader")
    with pytest.raises(SearchV2Unavailable) as error:
        holder.current()
    assert error.value.status_code == 503
    await holder.load(digest)
    async with holder.acquire() as leased:
        await holder.close()
        assert leased.path.exists()
        with pytest.raises(SearchV2Unavailable):
            async with holder.acquire():
                pytest.fail("accepted a new search after shutdown")
    assert not leased.path.exists()


async def test_no_downgrade_or_reextraction(pair: Pair, tmp_path: Path) -> None:
    """Old publications and repeated notices leave the active directory alone."""
    storage, manifest, first, _ = pair
    older = await _manifest(storage, manifest, content_generation=6)
    same_revision = await _manifest(storage, manifest, access_generation=4)
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    await holder.load(first)
    active = holder.current()
    await storage.delete(first)
    await holder.load(first)
    await holder.load(older)
    assert holder.current() is active
    assert list(root.iterdir()) == [active.path]
    await holder.load(same_revision)
    assert holder.current().manifest_digest == same_revision
    assert not active.path.exists()


async def _unexpected_extract(digest: str, target: Path) -> None:
    """Make a late rejection observable even if cleanup would hide the extraction."""
    pytest.fail(f"extracted {digest} into {target} before validation")


@pytest.mark.parametrize(
    "field", ["schema_version", "normalizer_version", "taxonomy_version"]
)
async def test_incompatible_manifest(
    pair: Pair,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
) -> None:
    """A different format must fail before the artifact reaches disk."""
    storage, manifest, first, _ = pair
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    await holder.load(first)
    active = holder.current()
    value = "sha256:" + "f" * 64 if field == "taxonomy_version" else 999
    digest = await _manifest(storage, manifest, **{field: value})
    monkeypatch.setattr(storage, "extract_dir", _unexpected_extract)
    with pytest.raises(ValueError, match=field):
        await holder.load(digest)
    assert holder.current() is active
    assert list(root.iterdir()) == [active.path]


@pytest.mark.parametrize("version", [1, 2])
async def test_rejects_old_schema_manifest_before_extraction(
    pair: Pair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    """Pairs without stored task text fail validation before extraction."""
    storage, manifest, first, _ = pair
    assert manifest.schema_version == 3
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    await holder.load(first)
    active = holder.current()
    old_digest = await _manifest(storage, manifest, schema_version=version)
    monkeypatch.setattr(storage, "extract_dir", _unexpected_extract)
    with pytest.raises(ValueError, match="schema_version_changed"):
        await holder.load(old_digest)
    assert holder.current() is active
    assert list(root.iterdir()) == [active.path]


async def test_bad_manifest(pair: Pair, tmp_path: Path) -> None:
    """Unreadable, oversized and substituted CAS manifests cannot install a pair."""
    storage, manifest, digest, _ = pair
    holder = SearchV2Holder(storage, tmp_path / "reader")
    broken = await storage.put_bytes(b"{")
    with pytest.raises(ValueError):
        await holder.load(broken.digest)
    oversized = await storage.put_bytes(
        manifest.model_dump_json().encode().ljust(SMALL_OBJECT_BYTES + 1)
    )
    with pytest.raises(TooLarge):
        await holder.load(oversized.digest)
    storage._path_for(digest).write_bytes(
        manifest.model_copy(update={"content_generation": 8}).model_dump_json().encode()
    )
    with pytest.raises(CorruptObject):
        await holder.load(digest)
    with pytest.raises(SearchV2Unavailable):
        holder.current()


async def test_default_uses_available_space(pair: Pair, tmp_path: Path) -> None:
    """The reader can load a pair alongside 256 MiB of existing files."""
    storage, _, digest, _ = pair
    root = tmp_path / "reader"
    root.mkdir()
    with (root / "retained").open("wb") as retained:
        retained.truncate(256 * 1024**2)
    holder = SearchV2Holder(storage, root)
    try:
        await holder.load(digest)
    except TooLarge:
        pytest.fail("rejected a valid pair despite sufficient free space")
    assert holder.current().task.searcher().num_docs == 1


@pytest.mark.parametrize("resource", ["budget", "free", "free_with_budget"])
async def test_staging_headroom(
    pair: Pair,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
) -> None:
    """One byte short for archive plus unpacked files must reject before extraction."""
    storage, manifest, digest, _ = pair
    required = manifest.unpacked_bytes + await storage.stat(manifest.artifact_digest)
    root = tmp_path / "reader"
    if resource == "budget":
        holder = SearchV2Holder(storage, root, budget_bytes=required - 1)
    else:
        budget = required if resource == "free_with_budget" else None
        holder = SearchV2Holder(storage, root, budget_bytes=budget)
        monkeypatch.setattr(
            shutil, "disk_usage", lambda _: SimpleNamespace(free=required - 1)
        )
    monkeypatch.setattr(storage, "extract_dir", _unexpected_extract)
    with pytest.raises(TooLarge):
        await holder.load(digest)
    assert not list(root.glob("*"))


@pytest.mark.timeout(5, func_only=True)
async def test_restart_recovers_space_without_removing_leased_pairs(
    pair: Pair, tmp_path: Path
) -> None:
    """Reclaim an abandoned extraction before checking space and protect peers."""
    storage, manifest, first, second = pair
    root = tmp_path / "reader"
    orphan = root / uuid4().hex
    orphan.mkdir(parents=True)
    await storage.extract_dir(manifest.artifact_digest, orphan)
    unrelated = root / "unrelated"
    unrelated.mkdir()
    link = root / uuid4().hex
    link.symlink_to(unrelated, target_is_directory=True)
    budget = (
        manifest.unpacked_bytes
        + await storage.stat(manifest.artifact_digest)
        + link.lstat().st_size
    )
    holder = SearchV2Holder(storage, root, budget_bytes=budget)
    peer = SearchV2Holder(storage, root)
    try:
        await holder.load(first)
    except TooLarge:
        pytest.fail("the abandoned pair exhausted the staging budget")
    assert not orphan.exists()
    async with holder.acquire() as leased:
        await holder.close()
        await peer.load(second)
        index = tantivy.Index.open(str(leased.path / "task"))
        assert index.searcher().num_docs == 1
        assert peer.current().task.searcher().num_docs == 2
    await peer.close()
    assert set(root.iterdir()) == {unrelated, link}
    assert link.is_symlink() and unrelated.is_dir()


@pytest.mark.timeout(5)
async def test_budget_tracks_retired_generations(pair: Pair, tmp_path: Path) -> None:
    """Exactly two unpacked generations and a download fit until a lease retires."""
    storage, manifest, first, _ = pair
    second = await _manifest(storage, manifest, content_generation=8)
    third = await _manifest(storage, manifest, content_generation=9)
    budget = 2 * manifest.unpacked_bytes + await storage.stat(manifest.artifact_digest)
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root, budget_bytes=budget)
    await holder.load(first)
    async with holder.acquire() as old:
        await holder.load(second)
        active = holder.current()
        with pytest.raises(TooLarge):
            await holder.load(third)
        assert holder.current() is active
        assert set(root.iterdir()) == {old.path, active.path}
    await holder.load(third)
    assert holder.current().manifest_digest == third
    assert list(root.iterdir()) == [holder.current().path]


@pytest.mark.parametrize("field", ["benchmark_count", "task_count", "unpacked_bytes"])
async def test_wrong_pair_metrics(pair: Pair, tmp_path: Path, field: str) -> None:
    """Reject a mismatched manifest and clean up both directories together."""
    storage, manifest, first, _ = pair
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    await holder.load(first)
    active = holder.current()
    digest = await _manifest(storage, manifest, **{field: 0})
    with pytest.raises(ValueError, match=field):
        await holder.load(digest)
    assert holder.current() is active
    assert list(root.iterdir()) == [active.path]


async def test_wrong_schema(pair: Pair, tmp_path: Path) -> None:
    """Matching record counts alone cannot distinguish transposed indexes."""
    storage, manifest, first, _ = pair
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    await holder.load(first)
    active = holder.current()
    swapped = tmp_path / "swapped"
    shutil.copytree(active.path / "task", swapped / "benchmark")
    shutil.copytree(active.path / "benchmark", swapped / "task")
    artifact = await storage.put_dir(swapped)
    digest = await _manifest(storage, manifest, artifact_digest=artifact.digest)
    with pytest.raises(ValueError, match="schema"):
        await holder.load(digest)
    assert holder.current() is active
    assert list(root.iterdir()) == [active.path]


async def test_broken_archive(pair: Pair, tmp_path: Path) -> None:
    """Neither a corrupt archive nor a missing one can displace a working pair."""
    storage, manifest, first, _ = pair
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    await holder.load(first)
    active = holder.current()
    broken = await storage.put_bytes(b"invalid gzip")
    digest = await _manifest(storage, manifest, artifact_digest=broken.digest)
    with pytest.raises(gzip.BadGzipFile):
        await holder.load(digest)
    await storage.delete(broken.digest)
    with pytest.raises(FileNotFoundError):
        await holder.load(digest)
    assert holder.current() is active
    assert list(root.iterdir()) == [active.path]


@pytest.mark.timeout(5)
async def test_cancel_during_extract(
    pair: Pair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled load waits for extraction before removing its partial tree."""
    storage, _, first, second = pair
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    await holder.load(first)
    active = holder.current()
    started = asyncio.Event()
    finish = asyncio.Event()
    written: list[Path] = []
    extract = storage.extract_dir

    async def paused(digest: str, path: Path) -> None:
        """Let cancellation arrive while storage is still writing."""
        started.set()
        await finish.wait()
        await extract(digest, path)
        written.append(path)

    monkeypatch.setattr(storage, "extract_dir", paused)
    task = asyncio.create_task(holder.load(second))
    await started.wait()
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(written) == 1 and not written[0].exists()
    assert holder.current() is active
    assert list(root.iterdir()) == [active.path]


async def test_live_binding(pair: Pair, tmp_path: Path) -> None:
    """Grant changes invalidate cursors without asking for a rebuild."""
    storage, _, digest, _ = pair
    holder = SearchV2Holder(storage, tmp_path / "reader")
    await holder.load(digest)
    session = Mock(spec=AsyncSession)
    result = Mock()
    result.one.side_effect = [
        (Decimal(c), Decimal(a)) for c, a in [(7, 4), (7, 5), (8, 5)]
    ]
    session.execute.return_value = result
    async with holder.acquire() as leased:
        original = await leased.read_revision(session)
        assert original.binding.manifest_digest == digest
        assert original.binding.content_generation == 7
        assert original.binding.access_generation == 4
        revoked = await leased.read_revision(session)
        assert not revoked.accepts(original.binding)
        assert revoked.binding.access_generation == 5
        assert revoked.rebuild_reason is None
        stale = await leased.read_revision(session)
        assert stale.rebuild_reason == "content_generation_advanced"
        assert stale.accepts(revoked.binding)
        assert not stale.accepts(replace(revoked.binding, content_generation=6))
        assert not stale.accepts(
            replace(revoked.binding, manifest_digest="sha256:" + "a" * 64)
        )


@pytest.mark.timeout(5)
async def test_concurrent_publications(
    pair: Pair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Overlapping loads must leave one complete pair."""
    storage, _, first, second = pair
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root)
    started = asyncio.Event()
    finish = asyncio.Event()
    extract = storage.extract_dir

    async def paused(digest: str, path: Path) -> None:
        """Hold the first load at the point where an unlocked load would race."""
        started.set()
        await finish.wait()
        await extract(digest, path)

    monkeypatch.setattr(storage, "extract_dir", paused)
    loading = asyncio.create_task(holder.load(first))
    await started.wait()
    with pytest.raises(SearchV2Unavailable):
        holder.current()
    newer = asyncio.create_task(holder.load(second))
    finish.set()
    await asyncio.gather(loading, newer)
    assert holder.current().manifest_digest == second
    assert list(root.iterdir()) == [holder.current().path]


@pytest.mark.timeout(5)
@pytest.mark.parametrize("rejected", [False, True], ids=["retired", "rejected"])
async def test_cleanup_failure_counts_against_budget(
    pair: Pair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejected: bool
) -> None:
    """A failed removal still costs space until the leftover files disappear."""
    storage, manifest, first, _ = pair
    second = await _manifest(
        storage, manifest, content_generation=8, task_count=0 if rejected else 1
    )
    third = await _manifest(storage, manifest, content_generation=9)
    budget = 2 * manifest.unpacked_bytes + await storage.stat(manifest.artifact_digest)
    root = tmp_path / "reader"
    holder = SearchV2Holder(storage, root, budget_bytes=budget)
    await holder.load(first)

    def denied(path: Path, ignore_errors: bool = False) -> None:
        """Simulate a read-only tree even when the test runs as root."""
        if not ignore_errors:
            raise PermissionError(path)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", denied)
        if rejected:
            with pytest.raises(ValueError, match="task_count"):
                await holder.load(second)
        else:
            await holder.load(second)

    active = holder.current()
    assert active.manifest_digest == (first if rejected else second)
    [leftover] = set(root.iterdir()) - {active.path}
    with pytest.raises(TooLarge):
        await holder.load(third)
    assert holder.current() is active
    shutil.rmtree(leftover)
    await holder.load(third)
    assert holder.current().manifest_digest == third
