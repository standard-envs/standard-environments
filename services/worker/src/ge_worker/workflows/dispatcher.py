"""The singleton that starts job workflows, delivers cancellations and admits
capacity. It holds no per-job state: every pass re-reads the rows."""

from __future__ import annotations

import contextlib
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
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
#: Added after dispatchers were running: behind a patch, so their histories replay.
PLUGIN_RUN_PASS = "dispatch_start_plugin_runs"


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
            names = list(PASS_ACTIVITIES)
            if workflow.patched("plugin-run-pass"):
                names.append(PLUGIN_RUN_PASS)
            elif not workflow.unsafe.is_replaying():
                # A run begun before the pass decided `patched` once, on replay; only a
                # new run takes it up. A replayed history adds no command here.
                workflow.continue_as_new(request)
            if workflow.patched("task-qa-pass"):
                names.append("dispatch_task_qa")
            elif not workflow.unsafe.is_replaying():
                workflow.continue_as_new(request)
            for name in names:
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


__all__ = ["PASS_ACTIVITIES", "PLUGIN_RUN_PASS", "JobDispatcherWorkflow"]
