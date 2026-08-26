from __future__ import annotations

import asyncio

from ge_api.services import temporal_control
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings


async def test_concurrent_first_use_shares_one_temporal_connection(
    monkeypatch,
) -> None:
    calls = 0
    release = asyncio.Event()

    async def connect(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        await release.wait()
        return object()

    monkeypatch.setattr(temporal_control.Client, "connect", connect)
    control = TemporalDatasetWorkflowClient(TemporalSettings())

    first = asyncio.create_task(control._client())  # noqa: SLF001
    second = asyncio.create_task(control._client())  # noqa: SLF001
    await asyncio.sleep(0)
    release.set()
    first_client, second_client = await asyncio.gather(first, second)

    assert calls == 1
    assert first_client is second_client
