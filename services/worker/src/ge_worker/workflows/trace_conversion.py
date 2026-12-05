"""Durable timerless workflow for converting one uploaded trace group to masked ATIF."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

with workflow.unsafe.imports_passed_through():
    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import STARTED_CANCELLED, STARTED_FAILURE, Seen
    from ge_worker.workflows.retry import ONE_ATTEMPT, RESTART_SAFE

_STEP_TIMEOUT = timedelta(minutes=5)
_POLL_OUTAGE = timedelta(minutes=30)


@workflow.defn(name="TraceConversionWorkflow")
class TraceConversionWorkflow:
    """Launch sandboxed trace conversion, wait timerlessly for wake, then file lanes."""

    def __init__(self) -> None:
        """Start with no wake signal pending."""
        self._woken = False

    @workflow.signal
    def wake(self) -> None:
        """Signal that the conversion execution finished or its group was deleted."""
        self._woken = True

    @workflow.run
    async def run(self, group_id: str) -> None:
        """Launch once, wait without timers until woken, and always file or clean up."""
        execution = ""
        launch_handle: workflow.ActivityHandle[str] | None = None
        should_finish = False
        seen = Seen(
            state=ExecutionState.FAILED,
            message="trace conversion did not start",
        )
        try:
            launch_handle = workflow.start_activity(
                "trace_conversion_launch",
                args=[group_id],
                start_to_close_timeout=_STEP_TIMEOUT,
                retry_policy=ONE_ATTEMPT,
                cancellation_type=(
                    workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED
                ),
                result_type=str,
            )
            execution = await asyncio.shield(launch_handle)
            if not execution:
                return
            should_finish = True
            while True:
                self._woken = False
                seen = await workflow.execute_activity(
                    "trace_conversion_poll",
                    args=[group_id, execution],
                    start_to_close_timeout=_STEP_TIMEOUT,
                    schedule_to_close_timeout=_POLL_OUTAGE,
                    retry_policy=RESTART_SAFE,
                    result_type=Seen,
                )
                if seen.state is not ExecutionState.RUNNING:
                    return
                await workflow.wait_condition(lambda: self._woken)
        except ActivityError as exc:
            execution = _started_execution(exc) or execution
            should_finish = True
            if (
                isinstance(exc.cause, ApplicationError)
                and exc.cause.type == STARTED_CANCELLED
            ):
                seen = Seen(state=ExecutionState.CANCELLED)
                raise CancelledError("cancelled during launch") from exc
            if isinstance(exc.cause, CancelledError):
                seen = Seen(state=ExecutionState.CANCELLED)
                raise
            cause = exc.cause
            seen = Seen(
                state=ExecutionState.FAILED,
                message=str(getattr(cause, "message", None) or cause or exc),
            )
        except asyncio.CancelledError:
            seen = Seen(state=ExecutionState.CANCELLED)
            if launch_handle is not None and not execution:
                launch_handle.cancel()
                try:
                    execution = await launch_handle
                except ActivityError as exc:
                    execution = _started_execution(exc)
            should_finish = True
            raise
        finally:
            if should_finish:
                await workflow.execute_activity(
                    "trace_conversion_finish",
                    args=[group_id, seen, execution],
                    start_to_close_timeout=_STEP_TIMEOUT,
                )


def _started_execution(exc: ActivityError) -> str:
    """Recover the execution handle serialized by a launch that already started."""
    cause = exc.cause
    if (
        isinstance(cause, ApplicationError)
        and cause.type in (STARTED_FAILURE, STARTED_CANCELLED)
        and cause.details
        and isinstance(cause.details[0], str)
    ):
        return cause.details[0]
    return ""


__all__ = ["TraceConversionWorkflow"]
