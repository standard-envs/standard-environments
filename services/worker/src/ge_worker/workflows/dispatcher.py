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
# polling-allowed: event-batch JobDispatcherWorkflow._until_next_look stored look_at
#: A look due within this is woken together with the next, so the loop never spins.
_MIN_LOOK_WAIT = 1.0
_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
)
#: Each pass runs these in order; each is set-based and safe to repeat.
PASS_ACTIVITIES = (
    "dispatch_start_workflows",
    "dispatch_admit",
    "dispatch_start_plugin_runs",
    "dispatch_task_qa",
    "dispatch_trace_conversions",
    "dispatch_start_awaiters",
    "dispatch_held_image_handoffs",
    "dispatch_wake_due",
)
#: Wakes rows whose look is due; a cancel now sets a look, so this replaces delivery.
WAKE_DUE_PASS = "dispatch_wake_due"
#: Markers every live dispatcher run carries; `deprecate_patch` keeps them readable.
RETIRED_PATCHES = ("plugin-run-pass", "task-qa-pass", "due-look-pass")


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
        for patch in RETIRED_PATCHES:
            workflow.deprecate_patch(patch)
        while True:
            self._woken = False
            # The reconcile's `dispatcher-wake` row replaces the 30 s fallback pass.
            wake_only = workflow.patched("reconcile-wake-v1")
            if not wake_only and not workflow.unsafe.is_replaying():
                workflow.continue_as_new(request)
            handoffs = workflow.patched("held-image-handoffs-v1")
            if not handoffs and not workflow.unsafe.is_replaying():
                workflow.continue_as_new(request)
            trace_conversions = workflow.patched("trace-conversion-pass-v1")
            if not trace_conversions and not workflow.unsafe.is_replaying():
                workflow.continue_as_new(request)
            next_look: float | None = None
            for name in PASS_ACTIVITIES:
                if name == "dispatch_held_image_handoffs" and not handoffs:
                    continue
                if name == "dispatch_trace_conversions" and not trace_conversions:
                    continue
                result = await self._run(name, request)
                if name == WAKE_DUE_PASS:
                    next_look = result
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(request)
            if wake_only:
                await self._until_next_look(request, next_look)
            else:
                await self._until_next_pass(request, next_look)

    async def _run(self, name: str, request: DispatcherInput) -> float | None:
        """One pass activity; the due-look pass returns seconds to the next look."""
        return await workflow.execute_activity(
            name,
            start_to_close_timeout=_PASS_TIMEOUT,
            heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
            retry_policy=_RETRY,
        )

    async def _until_next_look(
        self, request: DispatcherInput, next_look: float | None
    ) -> None:
        """Wait for a wake, running the due pass alone at each stored look before it."""
        while not self._woken:
            wait = None
            if next_look is not None:
                wait = timedelta(seconds=max(next_look, _MIN_LOOK_WAIT))
            with contextlib.suppress(TimeoutError):
                await workflow.wait_condition(lambda: self._woken, timeout=wait)
            if self._woken:
                return
            next_look = await self._run(WAKE_DUE_PASS, request)

    async def _until_next_pass(
        self, request: DispatcherInput, next_look: float | None
    ) -> None:
        """Sleep to the next pass, waking only due rows at each look due before it."""
        pass_ends = workflow.now() + timedelta(seconds=request.pass_seconds)
        while not self._woken:
            remaining = pass_ends - workflow.now()
            if remaining <= timedelta(0):
                return
            wait = remaining
            if next_look is not None:
                wait = min(wait, timedelta(seconds=max(next_look, _MIN_LOOK_WAIT)))
            with contextlib.suppress(TimeoutError):
                await workflow.wait_condition(lambda: self._woken, timeout=wait)
            if self._woken or wait == remaining:
                return
            next_look = await self._run(WAKE_DUE_PASS, request)


__all__ = [
    "PASS_ACTIVITIES",
    "WAKE_DUE_PASS",
    "JobDispatcherWorkflow",
]
