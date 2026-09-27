"""Housekeeping as Temporal Schedules, one row each; startup creates or updates them."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleListActionStartWorkflow,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)

from ge_worker.settings import WorkerSettings
from ge_worker.workflows.housekeeping import HousekeepingInput

logger = logging.getLogger(__name__)

_WORKFLOW = "HousekeepingWorkflow"


@dataclass(frozen=True)
class Sweep:
    schedule_id: str
    every: timedelta
    #: A `JobService` method, or `reconcile_orphans` on the activities.
    method: str


def housekeeping(settings: WorkerSettings) -> tuple[Sweep, ...]:
    """The Schedule rows; the reconcile interval paces credentials and the estate."""
    reconcile = timedelta(seconds=max(settings.reconcile_interval_seconds, 60))
    rows = [
        Sweep("gateway-route-sweep", timedelta(minutes=5), "sweep_gateway_routes"),
        Sweep("log-context-purge", timedelta(minutes=5), "purge_log_contexts"),
        Sweep("credential-refresh", reconcile, "refresh_credentials"),
        Sweep("task-runtime-index", timedelta(minutes=5), "index_task_runtime"),
        Sweep(
            "image-build-progress", timedelta(minutes=1), "recover_image_build_progress"
        ),
        Sweep("automatic-retry-sweep", timedelta(minutes=1), "sweep_automatic_retries"),
        Sweep("live-preview-sweep", timedelta(seconds=30), "sweep_live_previews"),
        Sweep("orphan-reconcile", timedelta(minutes=5), "reconcile_orphans"),
    ]
    if settings.reconcile_interval_seconds > 0:
        rows.append(Sweep("remote-lane-reconcile", reconcile, "reconcile_remote_lanes"))
    return tuple(rows)


def _schedule(sweep: Sweep, task_queue: str, heartbeat_seconds: float) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            _WORKFLOW,
            HousekeepingInput(method=sweep.method, heartbeat_seconds=heartbeat_seconds),
            id=f"housekeeping-{sweep.schedule_id}",
            task_queue=task_queue,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=sweep.every)]),
        # A slow sweep is skipped, never stacked behind itself.
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_schedules(
    client: Client, task_queue: str, settings: WorkerSettings
) -> None:
    """Create each row's Schedule, bring an existing one to the row, and delete
    a housekeeping Schedule no row names any more."""
    rows = housekeeping(settings)
    wanted = {sweep.schedule_id for sweep in rows}
    async for entry in await client.list_schedules():
        action = entry.schedule.action if entry.schedule else None
        if (
            entry.id not in wanted
            and isinstance(action, ScheduleListActionStartWorkflow)
            and action.workflow == _WORKFLOW
        ):
            await client.get_schedule_handle(entry.id).delete()
            logger.info("schedule %s removed", entry.id)
    for sweep in rows:
        schedule = _schedule(sweep, task_queue, settings.activity_heartbeat_seconds)
        try:
            await client.create_schedule(sweep.schedule_id, schedule)
        except ScheduleAlreadyRunningError:

            def _replace(
                _: ScheduleUpdateInput, schedule: Schedule = schedule
            ) -> ScheduleUpdate:
                return ScheduleUpdate(schedule=schedule)

            await client.get_schedule_handle(sweep.schedule_id).update(_replace)
        logger.info("schedule %s every %s", sweep.schedule_id, sweep.every)


__all__ = ["Sweep", "ensure_schedules", "housekeeping"]
