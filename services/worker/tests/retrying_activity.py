"""An activity environment that gives each try the heartbeat the try before it sent."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from typing import Any

from temporalio.testing import ActivityEnvironment


class RetryingActivity:
    """Runs an activity try by try, giving each the previous try's heartbeat."""

    def __init__(self) -> None:
        """Start with no heartbeat sent."""
        self._details: tuple[Any, ...] = ()
        self._env = ActivityEnvironment()
        self._env.on_heartbeat = self._heartbeat

    def _heartbeat(self, *details: Any) -> None:
        """Keep the newest heartbeat for the next try."""
        self._details = details

    async def attempt(
        self, number: int, activity: Callable[..., Awaitable[Any]], *args: Any
    ) -> Any:
        """Run *activity* as try *number*."""
        self._env.info = dataclasses.replace(
            self._env.info, attempt=number, heartbeat_details=self._details
        )
        return await self._env.run(activity, *args)
