"""Small real-listing transport probe and manifest response parity."""

import asyncio
import json
import time

import sqlalchemy as sa
from prompt_workspace_helpers import _listing, _many_tasks
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.db.tables import Task


async def test_listing_manifest_transport_probe(
    client, session, users, repo, tmp_path, bundle_storage, monkeypatch
):
    """Measure repeated uncached requests with controlled storage latency and parity."""
    benchmark, _ = await _many_tasks(
        client, session, bundle_storage, repo, tmp_path, count=17
    )
    digests = set(await session.scalars(sa.select(Task.archive_digest)))
    original = bundle_storage.get_prefix
    active = peak = reads = 0

    async def delayed(key, cap):
        """Model equal remote manifest latency without changing actual stored bytes."""
        nonlocal active, peak, reads
        if key not in digests:
            return await original(key, cap)
        active += 1
        peak = max(peak, active)
        reads += 1
        try:
            await asyncio.sleep(0.02)
            return await original(key, cap)
        finally:
            active -= 1

    monkeypatch.setattr(bundle_storage, "get_prefix", delayed)
    expected = None
    samples = []
    for _ in range(3):
        started = time.perf_counter()
        response = await _listing(client, benchmark)
        samples.append(round(time.perf_counter() - started, 6))
        assert response.status_code == 200, response.text
        rows = response.json()["tasks"]
        if expected is None:
            expected = rows
        assert rows == expected and len(rows) == 17
    assert reads == 3 * len(digests)
    print(
        json.dumps({"seconds": samples, "manifest_reads": reads, "peak_fetches": peak})
    )
