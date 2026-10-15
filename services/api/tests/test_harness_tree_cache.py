"""Bounded tree caching accounts for paths once and keeps LRU metadata coherent."""

import asyncio
import threading
from collections import OrderedDict, deque

import pytest

from ge_api.services import harness_upstream as upstream


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    """Keep each cache scenario independent of retained production module state."""
    monkeypatch.setattr(upstream, "_TREES", OrderedDict())


def stub_trees(monkeypatch, trees):
    """Return controlled validated trees and record each upstream cache miss."""
    remaining = deque(trees)
    reads = []

    async def read(client, url, limit):
        """Count upstream requests without network access."""
        reads.append(url)
        return b"archive"

    def parse(data):
        """Supply one already-validated tree per cache miss."""
        return remaining.popleft()

    monkeypatch.setattr(upstream, "read_bounded", read)
    monkeypatch.setattr(upstream, "archive_tree", parse)
    return reads


async def test_cached_paths_are_estimated_once_off_loop(monkeypatch):
    """Later insertions and hits never re-encode cached paths on the event loop."""
    encodings = []

    class Path(str):
        """Record each accounting encode and the thread that performs it."""

        def encode(self, *args, **kwargs):
            """Observe accounting without changing the bytes used in its estimate."""
            encodings.append((str(self), threading.get_ident()))
            return super().encode(*args, **kwargs)

    first = {Path("first.py"): 1}
    second = {Path("second.py"): 2}
    reads = stub_trees(monkeypatch, [first, second])
    assert await upstream.tree_sizes(None, "repo/first", "a") is first
    assert await upstream.tree_sizes(None, "repo/second", "b") is second
    assert await upstream.tree_sizes(None, "repo/first", "a") is first
    assert [path for path, _ in encodings] == ["first.py", "second.py"]
    assert all(worker != threading.get_ident() for _, worker in encodings)
    assert len(reads) == 2


async def test_cache_entry_bound_and_hit_recency(monkeypatch):
    """The 65th tree evicts the least recent entry while cache hits renew recency."""
    stub_trees(monkeypatch, [{f"{number}.py": 1} for number in range(65)])
    for number in range(64):
        await upstream.tree_sizes(None, "repo/tree", str(number))
    await upstream.tree_sizes(None, "repo/tree", "0")
    await upstream.tree_sizes(None, "repo/tree", "64")
    assert len(upstream._TREES) == 64
    assert ("repo/tree", "0") in upstream._TREES
    assert ("repo/tree", "1") not in upstream._TREES


async def test_cache_byte_budget_and_oversized_tree(monkeypatch):
    """Byte accounting evicts oldest trees and never retains an oversized result."""
    monkeypatch.setattr(upstream, "_CACHE_BYTES", 70, raising=False)
    oversized = {"x" * 39: 1}
    stub_trees(monkeypatch, [{"one": 1}, {"two": 1}, {"tri": 1}, oversized])
    for key in ("first", "second", "third"):
        await upstream.tree_sizes(None, "repo/tree", key)
    assert list(upstream._TREES) == [("repo/tree", "second"), ("repo/tree", "third")]
    result = await upstream.tree_sizes(None, "repo/tree", "large")
    assert result is oversized
    assert not upstream._TREES


async def test_concurrent_same_key_replacement_does_not_double_account(monkeypatch):
    """Two misses completing for one key replace its estimate instead of adding both."""
    monkeypatch.setattr(upstream, "_CACHE_BYTES", 70, raising=False)
    started = asyncio.Queue()
    releases = [asyncio.Event(), asyncio.Event()]
    trees = [{"one": 1}, {"two": 2}, {"tri": 3}]
    request_count = 0

    async def read(client, url, limit):
        """Let the test order simultaneous misses for the same cache key."""
        nonlocal request_count
        number = request_count
        request_count += 1
        if number < 2:
            started.put_nowait(number)
            await releases[number].wait()
        return bytes([number])

    def parse(data):
        """Return the tree corresponding to each controlled upstream result."""
        return trees[data[0]]

    monkeypatch.setattr(upstream, "read_bounded", read)
    monkeypatch.setattr(upstream, "archive_tree", parse)
    tasks = [
        asyncio.create_task(upstream.tree_sizes(None, "repo/tree", "same"))
        for _ in range(2)
    ]
    try:
        await asyncio.wait_for(started.get(), 2)
        await asyncio.wait_for(started.get(), 2)
        releases[0].set()
        assert await tasks[0] is trees[0]
        releases[1].set()
        assert await tasks[1] is trees[1]
        assert await upstream.tree_sizes(None, "repo/tree", "same") is trees[1]
        await upstream.tree_sizes(None, "repo/tree", "other")
        assert len(upstream._TREES) == 2
        assert sum(entry.estimated_bytes for entry in upstream._TREES.values()) == 70
    finally:
        for release in releases:
            release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
