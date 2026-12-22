"""Registered publication fault injection at the bounded transfer boundary."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock

import pytest

from ge_api.services.dataset_transfers import DeferredUploads, transfer_objects
from ge_api.services.dataset_upload_inventory import InventoryConflict
from ge_core.ports.storage import StoredObject


def _inventory():
    """Simulate PostgreSQL granting every claim and retaining per-pass outcomes."""
    storage = Mock(upload_concurrency=4, upload_attempts=4, single_attempt=nullcontext)
    storage.is_transient.side_effect = lambda error: isinstance(error, ConnectionError)
    return Mock(
        storage=storage,
        claim=AsyncMock(side_effect=lambda keys, token: set(keys)),
        settle=AsyncMock(),
        manifest_digest="header",
    )


async def test_one_failure_leaves_1999_confirmed_before_first_retry() -> None:
    """Each worker holds one blob. Only the broken digest runs more than once."""
    inventory = _inventory()
    sizes = {f"sha256:{i:064x}": i for i in range(2000)}
    bad = next(iter(sizes))
    calls: Counter[str] = Counter()
    active = peak = 0

    async def upload(key):
        """Fail the first object permanently and keep all other streams healthy."""
        nonlocal active, peak
        calls[key] += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if key == bad:
            if calls[key] > 1:
                assert len(calls) == 2000
            raise ConnectionError
        return StoredObject(digest=key, size_bytes=sizes[key])

    with pytest.raises(DeferredUploads) as result:
        await transfer_objects(inventory, sizes, upload, sleep=AsyncMock())
    assert result.value.digests == (bad,)
    assert peak == 4
    assert calls.pop(bad) == 4
    assert list(calls.values()) == [1] * 1999
    completed = set().union(
        *(call.args[1] for call in inventory.settle.await_args_list)
    )
    assert completed == set(calls)
    assert inventory.settle.await_args.args[2] == {bad: "ConnectionError"}


async def test_receipt_conflict_beats_transport_error() -> None:
    """Never hide changed bytes behind the first transient exception."""
    inventory = _inventory()
    keys = [f"sha256:{i:064x}" for i in range(3)]

    async def upload(key):
        """Return another object's receipt in the same batch as a timeout."""
        if key == keys[0]:
            raise ConnectionError
        return StoredObject(digest=keys[2], size_bytes=1)

    with pytest.raises(InventoryConflict):
        await transfer_objects(
            inventory, dict.fromkeys(keys, 1), upload, sleep=AsyncMock()
        )
    assert inventory.settle.await_args.args[1] == {keys[2]}


async def test_cancel_stops_new_transfers_and_releases_batch() -> None:
    """Drain in-flight workers and save the receipt preceding cancellation."""
    inventory = _inventory()
    keys = [f"sha256:{i:064x}" for i in range(99)]
    started = []
    full = asyncio.Event()
    stopped = []

    async def upload(key):
        """Let one transfer finish before the other four are cancelled."""
        started.append(key)
        if key == keys[0]:
            return StoredObject(digest=key, size_bytes=1)
        if len(started) == 5:
            full.set()
        try:
            await asyncio.Future()
        finally:
            stopped.append(key)

    job = asyncio.create_task(
        transfer_objects(inventory, dict.fromkeys(keys, 1), upload)
    )
    async with asyncio.timeout(0.8):
        await full.wait()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    assert started == keys[:5]
    assert set(stopped) == set(keys[1:5])
    assert inventory.settle.await_args.args[1] == {keys[0]}


async def test_content_conflict_is_not_a_schema_or_transport_failure() -> None:
    """An adapter's byte mismatch must become a storage refusal."""
    inv = _inventory()
    with pytest.raises(InventoryConflict):
        await transfer_objects(
            inv, {"digest": 4}, AsyncMock(side_effect=ValueError("digest mismatch"))
        )
    assert inv.claim.await_count == 1


async def test_contested_digest_defers_while_other_work_finishes() -> None:
    """A live lease on one key never stops new work on another."""
    inv = _inventory()
    inv.claim.side_effect = lambda keys, token: {"own"}
    upload = AsyncMock(return_value=StoredObject(digest="own", size_bytes=5))
    with pytest.raises(DeferredUploads) as exc:
        await transfer_objects(inv, {"busy": 4, "own": 5}, upload)
    assert exc.value.digests == ("busy",)
    upload.assert_awaited_once_with("own")


async def test_retry_preserves_input_digest_order_and_uses_jitter() -> None:
    """A lost header acknowledgement leaves independent payloads free to finish."""
    inv = _inventory()
    delay = AsyncMock()
    upload = AsyncMock(
        side_effect=[
            ConnectionError(),
            StoredObject(digest="payload", size_bytes=1),
            StoredObject(digest="header", size_bytes=2),
        ]
    )
    result = await transfer_objects(
        inv, {"payload": 1, "header": 2}, upload, sleep=delay
    )
    assert list(result) == ["header", "payload"]
    assert [call.args[0] for call in upload.await_args_list] == [
        "header",
        "payload",
        "header",
    ]
    assert 0 <= delay.await_args.args[0] <= 0.05


async def test_slow_first_object_does_not_hold_back_next_claim_batch() -> None:
    """Other workers reach the next database batch while one upload is stalled."""
    inv = _inventory()
    last = asyncio.Event()
    sizes = {f"key-{i:03d}": 1 for i in range(501)}

    async def upload(key):
        """The very last file unlocks the very first."""
        if key == "key-000":
            await last.wait()
        elif key == "key-500":
            last.set()
        return StoredObject(digest=key, size_bytes=1)

    async with asyncio.timeout(0.5):
        assert len(await transfer_objects(inv, sizes, upload)) == 501


async def test_cancel_between_claim_commit_and_return_releases_token() -> None:
    """The database can commit the claim before the caller gets its result."""
    inv = _inventory()
    committed = asyncio.Event()

    async def claim(keys, token):
        """Simulate a database commit followed by a delayed response."""
        committed.set()
        await asyncio.Future()

    inv.claim.side_effect = claim
    job = asyncio.create_task(transfer_objects(inv, {"claimed": 1}, AsyncMock()))
    async with asyncio.timeout(0.8):
        await committed.wait()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    inv.settle.assert_awaited_once_with(
        inv.claim.await_args.args[1], set(), {}, keys={"claimed"}, deferred=set()
    )


async def test_lost_settle_response_replays_only_the_same_token() -> None:
    """A failed settlement keeps its original fence during cleanup."""
    inv = _inventory()
    inv.settle.side_effect = [ConnectionError(), None]
    upload = AsyncMock(return_value=StoredObject(digest="written", size_bytes=1))
    with pytest.raises(ExceptionGroup) as group:
        await transfer_objects(inv, {"written": 1}, upload)
    assert isinstance(group.value.exceptions[0], ConnectionError)
    assert inv.settle.await_count == 2
    assert inv.settle.await_args_list[0] == inv.settle.await_args_list[1]
    upload.assert_awaited_once()


async def test_partial_snapshot_is_removed_before_retry(tmp_path) -> None:
    """A transient read error can leave a private copy behind before upload."""
    from ge_api.services.harbor_dataset_import import (
        EnvelopeSource,
        ImportLimits,
        ObjectRecord,
    )
    from ge_core.layer_manifest import digest_bytes

    data = b"validated"
    key = digest_bytes(data)
    record = ObjectRecord(
        digest=key, kind="blob", content_type=None, size_bytes=len(data)
    )
    reader = Mock()
    path = tmp_path / key.removeprefix("sha256:")

    def partial_copy(*args, **kwargs):
        """Fail after exclusive creation so a second attempt needs a clean path."""
        with path.open("xb") as f:
            f.write(data)
        if reader.snapshot_object.call_count == 1:
            raise ConnectionError
        return path

    reader.snapshot_object.side_effect = partial_copy
    source = EnvelopeSource(reader, 0, tmp_path, ImportLimits())
    storage = AsyncMock()
    with pytest.raises(ConnectionError):
        await source.upload(storage, record)
    assert not path.exists()
    await source.upload(storage, record)
    storage.put_file.assert_awaited_once()
    assert not path.exists()
