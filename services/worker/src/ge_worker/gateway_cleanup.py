"""The control-queue activity that cleans one deployment's gateway leftovers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_core.ports.gateway_cleanup import CleanupRequest, CleanupResult
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.service import GatewayCleanupRefused, JobService


class GatewayCleanupActivities:
    """The deployment's cleanup activity, with legacy and versioned outcomes."""

    def __init__(self, service: JobService) -> None:
        """The deployment's job service, which holds its gateway and secret store."""
        self.service = service

    @activity.defn(name="gateway_cleanup_pass")
    async def clean(
        self, request: CleanupRequest | None = None
    ) -> CleanupResult | None:
        """Return exact outcomes, preserving the old no-input refusal behavior."""
        async with heartbeating():
            try:
                if request is not None:
                    return await self.service.run_gateway_cleanup(request)
                activity.logger.info("gateway cleanup legacy pass (no input)")
                await self.service.run_gateway_cleanup()
                return None
            except GatewayCleanupRefused as refused:
                raise ApplicationError(
                    str(refused), type="GatewayCleanupRefused", non_retryable=True
                ) from refused

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.clean]
