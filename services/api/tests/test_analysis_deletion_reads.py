"""Bounded independent reads finish or drain before deletion proceeds."""

import asyncio
from uuid import UUID

import pytest

from ge_api.services.analysis_deletion import _observed_results
from ge_core.plugin_exec import PluginResult


class ResultStore:
    """Track active reads and return distinct validated roots."""

    def __init__(self):
        """Start without in-flight work."""
        self.active = 0
        self.peak = 0
        self.completed = 0

    async def read_prefix(self, name, max_bytes):
        """Keep each read active across a scheduler turn."""
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)
            self.completed += 1
            number = UUID(name.split("/")[1]).int
            return (
                PluginResult(exit_code=0, report=f"sha256:{number:064x}")
                .model_dump_json()
                .encode()
            )
        finally:
            self.active -= 1


async def test_result_reads_are_bounded_and_complete():
    """All batches contribute roots with at most eight simultaneous downloads."""
    store = ResultStore()
    roots = await _observed_results(store, [UUID(int=i) for i in range(1, 20)])
    assert {result.report for result in roots.values()} == {
        f"sha256:{i:064x}" for i in range(1, 20)
    }
    assert store.peak == 8
    assert store.completed == 19
    assert store.active == 0


@pytest.mark.parametrize("failure", ["read", "cancel"])
async def test_result_read_failure_drains_every_task(failure):
    """A failing or cancelled batch leaves no read running after propagation."""
    started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0

    class BlockingStore:
        """Hold one full batch until failure or caller cancellation."""

        async def read_prefix(self, name, max_bytes):
            """Count entry and exit even when the caller cancels a read."""
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 8:
                started.set()
            try:
                if UUID(name.split("/")[1]).int == 0:
                    await release.wait()
                else:
                    await asyncio.Event().wait()
                raise OSError("download failed")
            finally:
                active -= 1

    task = asyncio.create_task(
        _observed_results(BlockingStore(), [UUID(int=i) for i in range(20)])
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        if failure == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            with pytest.raises(OSError, match="download failed"):
                await task
        assert peak == 8
        assert active == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
