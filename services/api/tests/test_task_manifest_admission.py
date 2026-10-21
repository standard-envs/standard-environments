"""Central manifest admission bounds active buffers across direct and batch readers."""

import asyncio
import json
import threading

import pytest

from ge_api.services import task_tree
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest


async def _manifests(storage, count=4):
    """Store small distinct canonical objects through the real storage adapter."""
    result = []
    for index in range(count):
        entries = tuple(
            LayerEntry(path=f"manifest-{index}/directory-{entry}", directory=True)
            for entry in range(20)
        )
        entries = tuple(sorted(entries, key=lambda entry: entry.path))
        raw = encode_layer_manifest(entries)
        stored = await storage.put_bytes(raw)
        result.append((stored.digest, entries, len(raw)))
    return result


async def test_direct_and_budget_reads_share_admission_before_fetch(
    bundle_storage, monkeypatch
):
    """Queued consumers hold no fetched raw objects while a decoder is active."""
    objects = await _manifests(bundle_storage)
    entered, release = threading.Event(), threading.Event()
    all_started = asyncio.Event()
    reads, started = [], 0
    decode = task_tree._decode_entries
    read = task_tree._read_manifest
    get_prefix = bundle_storage.get_prefix

    def blocked(*args):
        """Hold actual decoding so all other callers reach the shared boundary."""
        entered.set()
        assert release.wait(10)
        return decode(*args)

    async def observed(*args, **kwargs):
        """Observe each central call without replacing its scheduling behavior."""
        nonlocal started
        started += 1
        if started == len(objects):
            all_started.set()
        return await read(*args, **kwargs)

    async def fetched(key, cap):
        """Record only actual raw-buffer acquisition through the real adapter."""
        reads.append(key)
        return await get_prefix(key, cap)

    monkeypatch.setattr(task_tree, "_decode_entries", blocked)
    monkeypatch.setattr(task_tree, "_read_manifest", observed)
    monkeypatch.setattr(bundle_storage, "get_prefix", fetched)
    first = asyncio.create_task(task_tree.read_manifest(bundle_storage, objects[0][0]))
    others = []
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        budget = task_tree.ManifestReadBudget()
        others = [
            asyncio.create_task(
                budget.read(bundle_storage, [item[0] for item in objects[1:3]])
            ),
            asyncio.create_task(task_tree.read_manifest(bundle_storage, objects[3][0])),
        ]
        await asyncio.wait_for(all_started.wait(), 5)
        print(
            json.dumps(
                {
                    "objects": len(objects),
                    "raw_bytes": sum(item[2] for item in objects),
                    "fetched_while_first_decode_blocked": len(reads),
                }
            )
        )
        assert reads == [objects[0][0]]
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, *others), 10)
    assert results[0] == objects[0][1]
    assert results[1] == {digest: entries for digest, entries, _ in objects[1:3]}
    assert results[2] == objects[3][1]


@pytest.mark.parametrize("stage", ["fetch", "decode"])
async def test_direct_manifest_cancellation_drains_before_releasing_admission(
    bundle_storage, monkeypatch, stage
):
    """Cancellation cannot let a second fetch overlap still-owned first work."""
    objects = await _manifests(bundle_storage, count=2)
    entered, release = threading.Event(), threading.Event()
    second_started = asyncio.Event()
    reads = []
    get_prefix, decode, read = (
        bundle_storage.get_prefix,
        task_tree._decode_entries,
        task_tree._read_manifest,
    )

    async def fetched(key, cap):
        """Hold the first actual fetch when testing cancellation during I/O."""
        reads.append(key)
        if stage == "fetch" and key == objects[0][0]:
            entered.set()
            await asyncio.to_thread(release.wait, 10)
        return await get_prefix(key, cap)

    def blocked(raw, digest, subject):
        """Hold the first real decoder thread until cancellation is observed."""
        if stage == "decode" and digest == objects[0][0]:
            entered.set()
            assert release.wait(10)
        return decode(raw, digest, subject)

    async def observed(storage, digest, *args):
        """Confirm the second caller has attempted the central admission boundary."""
        if digest == objects[1][0]:
            second_started.set()
        return await read(storage, digest, *args)

    monkeypatch.setattr(bundle_storage, "get_prefix", fetched)
    monkeypatch.setattr(task_tree, "_decode_entries", blocked)
    monkeypatch.setattr(task_tree, "_read_manifest", observed)
    first = asyncio.create_task(task_tree.read_manifest(bundle_storage, objects[0][0]))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not first.done()
        second = asyncio.create_task(
            task_tree.read_manifest(bundle_storage, objects[1][0])
        )
        await asyncio.wait_for(second_started.wait(), 5)
        assert reads == [objects[0][0]]
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        if second is not None:
            assert await asyncio.wait_for(second, 10) == objects[1][1]
    assert first.cancelled()


async def test_manifest_admission_releases_after_validation_failure(bundle_storage):
    """A refused object cannot prevent subsequent valid manifest reads."""
    [valid] = await _manifests(bundle_storage, count=1)
    corrupt = await bundle_storage.put_bytes(b"not a layer manifest")
    with pytest.raises(task_tree.TaskTreeUnavailable):
        await task_tree.read_manifest(bundle_storage, corrupt.digest)
    assert (
        await asyncio.wait_for(task_tree.read_manifest(bundle_storage, valid[0]), 5)
        == valid[1]
    )
