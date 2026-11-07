"""The one reconcile tick: start the registry rows due on this slot, await none."""

from __future__ import annotations

from datetime import datetime

from temporalio import workflow
from temporalio.common import SearchAttributeKey
from temporalio.exceptions import WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.housekeeping import HousekeepingInput
    from ge_worker.workflows.payloads import ReconcileInput, ReconcileRow

#: Set by the Schedule on every run it starts: the slot's nominal time, to the second.
_SCHEDULED_AT = SearchAttributeKey.for_datetime("TemporalScheduledStartTime")


def due_rows(
    rows: list[ReconcileRow], tick_seconds: float, at: datetime
) -> list[ReconcileRow]:
    """The rows whose period lands on the slot containing *at*."""
    slot = int(at.timestamp() // tick_seconds)
    return [row for row in rows if slot % row.every_ticks == 0]


@workflow.defn(name="ReconcileWorkflow")
class ReconcileWorkflow:
    """Each tick starts the due rows as their own `HousekeepingWorkflow` and ends."""

    @workflow.run
    async def run(self, request: ReconcileInput) -> int:
        """How many rows this tick started; a row still running is skipped."""
        at = workflow.info().typed_search_attributes.get(_SCHEDULED_AT)
        started = 0
        for row in due_rows(
            request.rows, request.tick_seconds, at or workflow.info().start_time
        ):
            try:
                await workflow.start_child_workflow(
                    "HousekeepingWorkflow",
                    HousekeepingInput(row.method, request.heartbeat_seconds),
                    id=f"housekeeping-{row.row_id}.{request.deployment}",
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
            except WorkflowAlreadyStartedError:
                continue
            started += 1
        return started


__all__ = ["ReconcileWorkflow", "due_rows"]
