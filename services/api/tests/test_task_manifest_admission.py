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
    """Direct and batch readers share eight raw buffers and one decoder."""
    objects = await _manifests(bundle_storage, count=10)
    entered, release = threading.Event(), threading.Event()
    all_started, eight_fetched = asyncio.Event(), asyncio.Event()
    reads, decodes, started = [], [], 0
    decode = task_tree._decode_entries
    read = task_tree._read_manifest
    get_prefix = bundle_storage.get_prefix

    def blocked(raw, digest, subject):
        """Hold actual decoding while other admitted storage reads complete."""
        decodes.append(digest)
        entered.set()
        assert release.wait(10)
        return decode(raw, digest, subject)

    async def observed(*args, **kwargs):
        """Observe every direct and batched caller reaching central admission."""
        nonlocal started
        started += 1
        if started == len(objects):
            all_started.set()
        return await read(*args, **kwargs)

    async def fetched(key, cap):
        """Record actual raw reads without changing their verified bytes."""
        reads.append(key)
        if len(reads) == 8:
            eight_fetched.set()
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
                budget.read(bundle_storage, [item[0] for item in objects[1:9]])
            ),
            asyncio.create_task(task_tree.read_manifest(bundle_storage, objects[9][0])),
        ]
        await asyncio.wait_for(all_started.wait(), 5)
        await asyncio.wait_for(eight_fetched.wait(), 5)
        print(
            json.dumps(
                {
                    "objects": len(objects),
                    "fetched_with_decoder_blocked": len(reads),
                    "active_decoders": len(decodes),
                }
            )
        )
        assert len(reads) == 8 and decodes == [objects[0][0]]
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, *others), 10)
    assert results[0] == objects[0][1]
    assert results[1] == {digest: entries for digest, entries, _ in objects[1:9]}
    assert results[2] == objects[9][1]


@pytest.mark.parametrize("stage", ["fetch", "decode", "queued-decode"])
async def test_direct_manifest_cancellation_drains_before_releasing_admission(
    bundle_storage, monkeypatch, stage
):
    """Cancellation keeps a saturated pipeline slot until owned work drains."""
    objects = await _manifests(bundle_storage, count=9)
    entered, release = threading.Event(), threading.Event()
    ninth_started, eight_fetched, target_fetched = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    reads = []
    get_prefix, decode, read = (
        bundle_storage.get_prefix,
        task_tree._decode_entries,
        task_tree._read_manifest,
    )

    async def fetched(key, cap):
        """Hold the first fetch and record all eight admitted pipeline buffers."""
        reads.append(key)
        if len(reads) == 8:
            eight_fetched.set()
        if key == objects[1][0]:
            target_fetched.set()
        if stage == "fetch" and key == objects[0][0]:
            entered.set()
            await asyncio.to_thread(release.wait, 10)
        return await get_prefix(key, cap)

    def blocked(raw, digest, subject):
        """Hold decoding so the remaining pipelines cannot release their slots."""
        if stage != "fetch" and digest == objects[0][0]:
            entered.set()
        assert release.wait(10)
        return decode(raw, digest, subject)

    async def observed(storage, digest, *args):
        """Confirm the ninth caller attempts the same central admission boundary."""
        if digest == objects[8][0]:
            ninth_started.set()
        return await read(storage, digest, *args)

    monkeypatch.setattr(bundle_storage, "get_prefix", fetched)
    monkeypatch.setattr(task_tree, "_decode_entries", blocked)
    monkeypatch.setattr(task_tree, "_read_manifest", observed)
    first = asyncio.create_task(task_tree.read_manifest(bundle_storage, objects[0][0]))
    others = []
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if stage == "queued-decode":
            others.append(first)
            first = asyncio.create_task(
                task_tree.read_manifest(bundle_storage, objects[1][0])
            )
            await asyncio.wait_for(target_fetched.wait(), 5)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done()
        start = 2 if stage == "queued-decode" else 1
        others += [
            asyncio.create_task(task_tree.read_manifest(bundle_storage, item[0]))
            for item in objects[start:]
        ]
        await asyncio.wait_for(ninth_started.wait(), 5)
        await asyncio.wait_for(eight_fetched.wait(), 5)
        assert len(reads) == 8 and objects[8][0] not in reads
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        results = await asyncio.wait_for(asyncio.gather(*others), 10)
    expected = (
        [objects[0][1]] + [item[1] for item in objects[2:]]
        if stage == "queued-decode"
        else [item[1] for item in objects[1:]]
    )
    assert results == expected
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
