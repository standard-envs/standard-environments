"""The keepalive job and plugin activity steps run inside."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

from temporalio.testing import ActivityEnvironment

from ge_worker.activity_heartbeat import heartbeating


async def test_a_keepalive_repeats_the_details_the_last_try_left() -> None:
    """Its pulses carry what the previous try saved, so a retry never erases it."""
    pulses: list[tuple[Any, ...]] = []

    def record(*details: Any) -> None:
        """Keep each pulse's details."""
        pulses.append(details)

    env = ActivityEnvironment()
    env.on_heartbeat = record
    env.info = dataclasses.replace(env.info, heartbeat_details=("escalated",))

    async def step() -> None:
        """Run inside the keepalive long enough for its first pulse."""
        async with heartbeating():
            await asyncio.sleep(0)

    await env.run(step)

    assert pulses == [("escalated",)]
