"""`list_jobs` waits for every region before it raises a region failure."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from google.cloud import batch_v1

from ge_core.gcp_batch.client import GoogleBatchClient

PROJECT = "proj"
REGION = "us-central1"
SLOW_SECONDS = 0.2


class _RegionApi:
    """Fake Batch API: `bad` fails; `slow` waits; `late` fails."""

    def __init__(self) -> None:
        """Start with no region finished."""
        self.finished: set[str] = set()

    def list_jobs(self, *, request: Any) -> list[batch_v1.Job]:
        """Run one region's list, failing or waiting as the fixture names require."""
        region = request.parent.rsplit("/", 1)[-1]
        if region == "bad":
            self.finished.add(region)
            raise RuntimeError("bad region unreachable")
        if region == "slow":
            time.sleep(SLOW_SECONDS)
        self.finished.add(region)
        if region == "late":
            raise ValueError("late region refused")
        return [batch_v1.Job(name=f"{request.parent}/jobs/{region}", uid=region)]


def _google_batch(api: _RegionApi) -> GoogleBatchClient:
    """A client over the fake API, built without touching Google credentials."""
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._project = PROJECT
    client._default_region = REGION
    client._client = api  # type: ignore[assignment]
    return client


async def test_list_jobs_waits_for_sibling_region_before_raising() -> None:
    """A failed region's error reaches the caller only after the sibling finished."""
    api = _RegionApi()
    client = _google_batch(api)
    with pytest.raises(RuntimeError, match="bad region unreachable"):
        await client.list_jobs("filter", regions=["bad", "slow"])
    assert "slow" in api.finished


async def test_list_jobs_raises_the_first_error_to_occur_not_the_first_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raise the error that happens first in time; `late` starts after `bad` fails."""
    api = _RegionApi()
    client = _google_batch(api)
    real_to_thread = asyncio.to_thread
    bad_failed = asyncio.Event()

    async def gated_to_thread(func: Any, region: str) -> Any:
        """Run one region; `late` waits until `bad`'s failure reaches the loop."""
        if region == "late":
            await asyncio.wait_for(bad_failed.wait(), timeout=5)
            return await real_to_thread(func, region)
        try:
            return await real_to_thread(func, region)
        except BaseException:
            bad_failed.set()
            raise

    monkeypatch.setattr(asyncio, "to_thread", gated_to_thread)
    with pytest.raises(RuntimeError, match="bad region unreachable"):
        await client.list_jobs("filter", regions=["late", "bad"])
    assert "late" in api.finished


async def test_list_jobs_keeps_region_order_when_no_region_fails() -> None:
    """Jobs come back in the order the regions were given, slow region first."""
    api = _RegionApi()
    client = _google_batch(api)
    views = await client.list_jobs("filter", regions=["slow", "fast"])
    assert [view.name for view in views] == [
        f"projects/{PROJECT}/locations/slow/jobs/slow",
        f"projects/{PROJECT}/locations/fast/jobs/fast",
    ]


async def test_a_jobs_own_times_are_read_and_an_empty_one_is_none() -> None:
    """Billing takes a job's last update as its end when its history has none."""
    updated = datetime(2026, 12, 22, 9, 30, tzinfo=UTC)
    api = _RegionApi()
    job = batch_v1.Job(name="projects/p/locations/r/jobs/j", update_time=updated)
    api.list_jobs = lambda *, request: [job]  # type: ignore[method-assign]
    [view] = await _google_batch(api).list_jobs("filter", regions=["r"])
    assert (view.create_time, view.update_time) == (None, updated)


class _HeldRegionApi(_RegionApi):
    """Fake Batch API whose one region blocks until the test releases it."""

    def __init__(self) -> None:
        """Start with the region not yet entered and not released."""
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def list_jobs(self, *, request: Any) -> list[batch_v1.Job]:
        """Enter the region, then block until the test releases it."""
        self.entered.set()
        self.release.wait(timeout=5)
        return []


async def test_cancelled_caller_returns_before_region_threads_finish() -> None:
    """Cancellation reaches the caller while the region thread is still blocked."""
    api = _HeldRegionApi()
    client = _google_batch(api)
    task = asyncio.ensure_future(client.list_jobs("filter", regions=["held"]))
    try:
        assert await asyncio.to_thread(api.entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
    finally:
        api.release.set()
