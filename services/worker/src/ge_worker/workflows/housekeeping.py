"""One scheduled sweep: a single activity on the control queue."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import ONE_ATTEMPT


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
            retry_policy=ONE_ATTEMPT,
        )


__all__ = ["HousekeepingInput", "HousekeepingWorkflow"]
