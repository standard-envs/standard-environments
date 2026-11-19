"""The control-queue activity that cleans one deployment's gateway leftovers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_worker.activity_heartbeat import heartbeating
from ge_worker.service import GatewayCleanupRefused, JobService


class GatewayCleanupActivities:
    """One pass over the keys, login entries and log contexts left to clean; a refusal
    fails the pass once the rest is done, and the workflow reruns it after a wait."""

    def __init__(self, service: JobService) -> None:
        """The deployment's job service, which holds its gateway and secret store."""
        self.service = service

    @activity.defn(name="gateway_cleanup_pass")
    async def clean(self) -> None:
        """Clean until nothing is left; a refused revoke or delete raises a
        non-retryable error, which the workflow's wait answers."""
        async with heartbeating():
            try:
                await self.service.run_gateway_cleanup()
            except GatewayCleanupRefused as refused:
                raise ApplicationError(
                    str(refused), type="GatewayCleanupRefused", non_retryable=True
                ) from refused

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.clean]
