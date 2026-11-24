"""The one reconcile loop: a long-lived workflow that starts the registry rows due on
each tick and awaits none."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.exceptions import (
    ApplicationError,
    WorkflowAlreadyStartedError,
    is_cancelled_exception,
)

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.housekeeping import HousekeepingInput
    from ge_worker.workflows.payloads import ReconcileInput, ReconcileRow

# polling-allowed: recovery ReconcileWorkflow.run the one reconcile timer per deployment

#: What a signal to a dispatcher that is not running fails with.
_NOT_FOUND = "ExternalWorkflowExecutionNotFound"
#: The housekeeping method that starts the dispatcher again (signal-with-start).
_REVIVE = ReconcileRow("dispatcher-wake", 1, "wake_dispatcher")
#: A `configure` bounds an open run from its next tick (patched 2026-11-23 after the
#: 2026-11-20 TMPRL1101 incident); the id gets the consuming tick, see `run`.
RECONCILE_BOUND_FROM_CONFIGURE = "reconcile-bound-from-configure"
#: Recorded only when a tick ends the run early, so a routine run adds no marker
#: and a replay of a tick that did not break stays on the old path.
ADOPT_ITERATION_BOUND = "reconcile-adopt-iteration-bound"


def slot_of(at: datetime, tick_seconds: float) -> int:
    """The tick slot containing *at*."""
    return int(at.timestamp() // tick_seconds)


def crossed(every_ticks: int, last: datetime, now: datetime, tick: float) -> bool:
    """Whether a multiple of *every_ticks* slots lies after *last*, up to *now*."""
    return slot_of(now, tick) // every_ticks > slot_of(last, tick) // every_ticks


def due_rows(
    rows: list[ReconcileRow], tick_seconds: float, last: datetime, now: datetime
) -> list[ReconcileRow]:
    """The rows whose period was crossed since *last*, so a late tick loses none."""
    return [r for r in rows if crossed(r.every_ticks, last, now, tick_seconds)]


def wake_due(request: ReconcileInput, last: datetime, now: datetime) -> bool:
    """Whether the dispatcher's nudge period was crossed since *last*."""
    return bool(request.dispatcher_id) and crossed(
        request.wake_every_ticks, last, now, request.tick_seconds
    )


def _read_child(child: workflow.ChildWorkflowHandle) -> None:
    """Read a completed child's failure while its parent run is open, ignoring
    cancellation."""
    if (
        not child.cancelled()
        and (error := child.exception()) is not None
        and not is_cancelled_exception(error)
    ):
        workflow.logger.warning("housekeeping child %s failed: %s", child.id, error)


async def _start_row(request: ReconcileInput, row: ReconcileRow) -> int:
    """Start *row* as a child that outlives the loop; 0 if it is still running."""
    try:
        child = await workflow.start_child_workflow(
            "HousekeepingWorkflow",
            HousekeepingInput(row.method, request.heartbeat_seconds),
            id=f"housekeeping-{row.row_id}.{request.deployment}",
            parent_close_policy=workflow.ParentClosePolicy.ABANDON,
        )
    except WorkflowAlreadyStartedError:
        return 0
    # Post-continue-as-new failures do not reach the closed parent (Temporal docs);
    # test_a_child_fails_after_its_parent_continues checks that boundary.
    # SDK 1.31 eviction cancels tracked tasks and suppresses deletion errors, so
    # preventing this SDK error needs no reader handoff or blocking rollover wait.
    child.add_done_callback(_read_child)
    return 1


async def _wake_dispatcher(request: ReconcileInput) -> int:
    """Signal the dispatcher; a missing one is started by the isolated revive row, and
    any other failure waits for the next due tick."""
    try:
        await workflow.get_external_workflow_handle(request.dispatcher_id).signal(
            "wake"
        )
    except ApplicationError as error:
        if error.type == _NOT_FOUND:
            return await _start_row(request, _REVIVE)
        workflow.logger.warning("dispatcher wake failed: %s", error)
    return 0


@workflow.defn(name="ReconcileWorkflow")
class ReconcileWorkflow:
    """Each tick starts the due rows as their own `HousekeepingWorkflow` and signals
    the dispatcher when due; a stalled row delays neither."""

    def __init__(self) -> None:
        """Nothing configured yet: the start input is the registry."""
        self._configured: ReconcileInput | None = None

    @workflow.signal
    def configure(self, request: ReconcileInput) -> None:
        """Use *request* from the next iteration on, including a lower tick count."""
        self._configured = request

    @workflow.run
    async def run(self, request: ReconcileInput) -> None:
        """Tick until this run reaches its current `iterations_per_run` (a configure
        signal can lower it) or the server suggests it, then continue as new."""
        last = request.last_at or workflow.now()
        bound, ticks = request.iterations_per_run, 0
        while ticks < bound:
            if self._configured is not None:
                request, self._configured = self._configured, None
                if workflow.patched(f"{RECONCILE_BOUND_FROM_CONFIGURE}/{ticks}"):
                    bound = request.iterations_per_run
            # The marker is recorded only when this tick ends the run early, so a
            # routine run adds none and a replay of a tick that did not break stays.
            if ticks >= request.iterations_per_run and workflow.patched(
                ADOPT_ITERATION_BOUND
            ):
                break
            now = workflow.now()
            work = [
                _start_row(request, row)
                for row in due_rows(request.rows, request.tick_seconds, last, now)
            ]
            if wake_due(request, last, now):
                work.append(_wake_dispatcher(request))
            for result in await asyncio.gather(*work, return_exceptions=True):
                if isinstance(result, Exception):
                    workflow.logger.warning("reconcile step failed: %s", result)
            last = now
            to_next = request.tick_seconds - now.timestamp() % request.tick_seconds
            await workflow.sleep(timedelta(seconds=to_next))
            ticks += 1
            if workflow.info().is_continue_as_new_suggested():
                break
        request = self._configured or request
        workflow.continue_as_new(replace(request, last_at=last))


__all__ = ["ReconcileWorkflow", "due_rows", "slot_of", "wake_due"]
