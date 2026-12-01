"""`GoogleBatchClient.list_jobs` waits for every region before it raises."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from google.cloud import batch_v1

from ge_core.gcp_batch.client import GoogleBatchClient

PROJECT = "proj"
REGION = "us-central1"
SLOW_SECONDS = 0.2


class _RegionApi:
    """Fake Batch API: region `bad` fails at once, `slow` answers after a wait."""

    def __init__(self) -> None:
        """Start with the slow region not yet finished."""
        self.slow_done = threading.Event()

    def list_jobs(self, *, request: Any) -> list[batch_v1.Job]:
        """Raise for `bad`, wait `SLOW_SECONDS` for `slow`, answer each region once."""
        region = request.parent.rsplit("/", 1)[-1]
        if region == "bad":
            raise RuntimeError("bad region unreachable")
        if region == "slow":
            time.sleep(SLOW_SECONDS)
            self.slow_done.set()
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
    assert api.slow_done.is_set()


async def test_list_jobs_keeps_region_order_when_no_region_fails() -> None:
    """Jobs come back in the order the regions were given, slow region first."""
    api = _RegionApi()
    client = _google_batch(api)
    views = await client.list_jobs("filter", regions=["slow", "fast"])
    assert [view.name for view in views] == [
        f"projects/{PROJECT}/locations/slow/jobs/slow",
        f"projects/{PROJECT}/locations/fast/jobs/fast",
    ]
