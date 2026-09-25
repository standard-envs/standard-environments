"""One scheduled sweep: a single activity on the control queue."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy


@dataclass(frozen=True)
class HousekeepingInput:
    method: str
    heartbeat_seconds: float = 120.0


@workflow.defn(name="HousekeepingWorkflow")
class HousekeepingWorkflow:
    @workflow.run
    async def run(self, request: HousekeepingInput) -> None:
        # The next scheduled run is the retry; one failed sweep is not retried.
        await workflow.execute_activity(
            "housekeeping",
            request.method,
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


__all__ = ["HousekeepingInput", "HousekeepingWorkflow"]
