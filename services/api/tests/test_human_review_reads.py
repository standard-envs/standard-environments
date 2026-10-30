"""Prepared document reads preserve CAS verification and worker ownership."""

import asyncio
import json
import threading
from contextlib import contextmanager

import pytest

from ge_api.db.tables.human_reviews import HumanReviewSample
from ge_api.services import human_review_reads as reads
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.storage_stream import CorruptObject


async def test_prepared_payload_reads_and_decodes_in_one_worker(tmp_path, monkeypatch):
    """Full document JSON decoding never runs on the API event-loop thread."""
    from test_human_reviews import _prepared

    expected = _prepared().model_dump(mode="json")
    storage = LocalFileStorage(tmp_path)
    stored = await storage.put_bytes(json.dumps(expected).encode())
    sample = HumanReviewSample(
        prepared_digest=stored.digest, prepared_size=stored.size_bytes
    )
    event_loop_thread = threading.get_ident()
    observed = []
    original_reader, original_loads = storage.open_reader, json.loads

    @contextmanager
    def reader(*args, **kwargs):
        """Record the thread owning both acquisition and close of the CAS reader."""
        observed.append(("open", threading.get_ident()))
        try:
            with original_reader(*args, **kwargs) as opened:
                yield opened
        finally:
            observed.append(("close", threading.get_ident()))

    def decode(payload):
        """Record the decoder thread while preserving the real JSON parser."""
        observed.append(("decode", threading.get_ident()))
        return original_loads(payload)

    monkeypatch.setattr(storage, "open_reader", reader)
    monkeypatch.setattr(reads.json, "loads", decode)
    assert await reads._prepared_payload(storage, sample) == expected
    assert [phase for phase, _ in observed] == ["open", "close", "decode"]
    assert len({thread for _, thread in observed}) == 1
    assert all(thread != event_loop_thread for _, thread in observed)


@pytest.mark.parametrize("failure", ["missing", "corrupt", "invalid_json"])
async def test_prepared_payload_preserves_storage_and_decode_failures(
    tmp_path, failure
):
    """Missing evidence stays unavailable; corrupt bytes and JSON fail closed."""
    storage = LocalFileStorage(tmp_path)
    payload = b"not json" if failure == "invalid_json" else b'{"documents": {}}'
    stored = await storage.put_bytes(payload)
    sample = HumanReviewSample(
        prepared_digest=stored.digest, prepared_size=stored.size_bytes
    )
    if failure == "missing":
        sample.prepared_digest = "sha256:" + "f" * 64
        expected_error = reads.HumanReviewNotFound
    elif failure == "corrupt":
        sample.prepared_size += 1
        expected_error = CorruptObject
    else:
        expected_error = json.JSONDecodeError
    with pytest.raises(expected_error):
        await reads._prepared_payload(storage, sample)


async def test_cancelled_prepared_payload_keeps_reader_owned_by_worker(
    tmp_path, monkeypatch
):
    """Cancelling a request never closes its still-running worker's CAS reader."""
    storage = LocalFileStorage(tmp_path)
    stored = await storage.put_bytes(b'{"documents": {}}')
    sample = HumanReviewSample(
        prepared_digest=stored.digest, prepared_size=stored.size_bytes
    )
    loop = asyncio.get_running_loop()
    opened, closed = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    original_reader = storage.open_reader
    threads = []

    @contextmanager
    def reader(*args, **kwargs):
        """Hold a real reader until cancellation reaches the awaiting request."""
        with original_reader(*args, **kwargs) as handle:
            threads.append(threading.get_ident())
            loop.call_soon_threadsafe(opened.set)
            try:
                if not release.wait(timeout=5):
                    raise AssertionError("test did not release the CAS worker")
                yield handle
            finally:
                threads.append(threading.get_ident())
                loop.call_soon_threadsafe(closed.set)

    monkeypatch.setattr(storage, "open_reader", reader)
    pending = asyncio.create_task(reads._prepared_payload(storage, sample))
    try:
        await asyncio.wait_for(opened.wait(), timeout=5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not closed.is_set()
    finally:
        release.set()
        await asyncio.wait_for(closed.wait(), timeout=5)
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    assert len(threads) == 2 and threads[0] == threads[1] != threading.get_ident()
