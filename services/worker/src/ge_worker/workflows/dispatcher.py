"""The singleton that starts job workflows, delivers cancellations and admits
capacity. It holds no per-job state: every pass re-reads the rows."""

from __future__ import annotations

import contextlib
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ge_api.services.temporal_control import (
        JOB_DISPATCHER_WORKFLOW_ID as DISPATCHER_WORKFLOW_ID,
    )
    from ge_worker.workflows.payloads import DispatcherInput

_PASS_TIMEOUT = timedelta(minutes=10)
_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
)
#: Each pass runs these in order; each is set-based and safe to repeat.
PASS_ACTIVITIES = (
    "dispatch_start_workflows",
    "dispatch_deliver_cancellations",
    "dispatch_admit",
)


@workflow.defn(name="JobDispatcherWorkflow")
class JobDispatcherWorkflow:
    def __init__(self) -> None:
        self._woken = False

    @workflow.signal
    def wake(self) -> None:
        """A row was inserted, cancelled or reopened: run a pass now."""
        self._woken = True

    @workflow.run
    async def run(self, request: DispatcherInput) -> None:
        while True:
            self._woken = False
            for name in PASS_ACTIVITIES:
                await workflow.execute_activity(
                    name,
                    start_to_close_timeout=_PASS_TIMEOUT,
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=_RETRY,
                )
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(request)
            with contextlib.suppress(TimeoutError):
                await workflow.wait_condition(
                    lambda: self._woken,
                    timeout=timedelta(seconds=request.pass_seconds),
                )


__all__ = ["DISPATCHER_WORKFLOW_ID", "PASS_ACTIVITIES", "JobDispatcherWorkflow"]
