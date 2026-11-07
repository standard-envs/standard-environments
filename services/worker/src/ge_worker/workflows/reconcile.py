"""The one reconcile tick: start the registry rows due on this slot, await none."""

from __future__ import annotations

from datetime import datetime

from temporalio import workflow
from temporalio.common import SearchAttributeKey
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.housekeeping import HousekeepingInput
    from ge_worker.workflows.payloads import ReconcileInput, ReconcileRow

#: Set by the Schedule on every run it starts: the slot's nominal time, to the second.
_SCHEDULED_AT = SearchAttributeKey.for_datetime("TemporalScheduledStartTime")
#: What a signal to a dispatcher that is not running fails with.
_NOT_FOUND = "ExternalWorkflowExecutionNotFound"
#: The housekeeping method that starts the dispatcher again (signal-with-start).
_REVIVE = ReconcileRow("dispatcher-wake", 1, "wake_dispatcher")


def slot_of(at: datetime, tick_seconds: float) -> int:
    """The tick slot containing *at*."""
    return int(at.timestamp() // tick_seconds)


def due_rows(
    rows: list[ReconcileRow], tick_seconds: float, at: datetime
) -> list[ReconcileRow]:
    """The rows whose period lands on the slot containing *at*."""
    slot = slot_of(at, tick_seconds)
    return [row for row in rows if slot % row.every_ticks == 0]


def wake_due(request: ReconcileInput, at: datetime) -> bool:
    """Whether the slot containing *at* is one the tick signals the dispatcher on."""
    slot = slot_of(at, request.tick_seconds)
    return bool(request.dispatcher_id) and slot % request.wake_every_ticks == 0


async def _start_row(request: ReconcileInput, row: ReconcileRow) -> int:
    """Start *row* as a child that outlives this tick; 0 if it is still running."""
    try:
        await workflow.start_child_workflow(
            "HousekeepingWorkflow",
            HousekeepingInput(row.method, request.heartbeat_seconds),
            id=f"housekeeping-{row.row_id}.{request.deployment}",
            parent_close_policy=workflow.ParentClosePolicy.ABANDON,
        )
    except WorkflowAlreadyStartedError:
        return 0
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
    """Each tick starts the due rows as their own `HousekeepingWorkflow`, signals the
    dispatcher when due, and ends."""

    @workflow.run
    async def run(self, request: ReconcileInput) -> int:
        """How many children this tick started; a row still running is skipped."""
        at = (
            workflow.info().typed_search_attributes.get(_SCHEDULED_AT)
            or workflow.info().start_time
        )
        started = 0
        for row in due_rows(request.rows, request.tick_seconds, at):
            started += await _start_row(request, row)
        if wake_due(request, at):
            started += await _wake_dispatcher(request)
        return started


__all__ = ["ReconcileWorkflow", "due_rows", "slot_of", "wake_due"]
