"""The housekeeping registry: data rows one reconcile Schedule per deployment runs."""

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
from temporalio.service import RPCError, RPCStatusCode

from ge_worker.settings import WorkerSettings
from ge_worker.workflows.payloads import ReconcileInput, ReconcileRow

logger = logging.getLogger(__name__)

_WORKFLOW = "ReconcileWorkflow"
#: One row per Schedule before the reconcile; startup deletes any it finds.
_ROW_WORKFLOW = "HousekeepingWorkflow"


#: How often a tick signals the dispatcher, which holds no timer: a lost wake costs at
#: most this long.
DISPATCHER_NUDGE = timedelta(seconds=30)


@dataclass(frozen=True)
class Sweep:
    """One registry row: an owner adds a line and a method, never a timer."""

    schedule_id: str
    every: timedelta
    #: A `JobService` method, or one named in the activities' `_ACTIVITY_SWEEPS`.
    method: str


def housekeeping(settings: WorkerSettings) -> tuple[Sweep, ...]:
    """The Schedule rows; the reconcile interval paces credentials and the estate."""
    reconcile = timedelta(seconds=max(settings.reconcile_interval_seconds, 60))
    rows = [
        Sweep("gateway-route-sweep", timedelta(minutes=5), "sweep_gateway_routes"),
        Sweep("log-context-purge", timedelta(minutes=5), "purge_log_contexts"),
        Sweep("credential-refresh", reconcile, "refresh_credentials"),
        Sweep("human-review-repair", timedelta(minutes=1), "prepare_human_reviews"),
        Sweep("round-registry", timedelta(minutes=5), "register_completed_rounds"),
        # The one timer over the score queue: a lost drain start waits for it.
        Sweep("score-drain-ask", timedelta(minutes=5), "ask_for_score_drain"),
        Sweep("campaign-reconcile", timedelta(minutes=5), "reconcile_campaigns"),
        Sweep(
            "image-build-progress", timedelta(minutes=1), "recover_image_build_progress"
        ),
        Sweep("automatic-retry-sweep", timedelta(minutes=1), "sweep_automatic_retries"),
        Sweep("live-preview-sweep", timedelta(seconds=30), "sweep_live_previews"),
        # Failure-only retry for a held runner image: no event says a registry is back.
        Sweep(
            "held-preparation-retry", timedelta(seconds=30), "retry_held_preparation"
        ),
        Sweep("orphan-reconcile", timedelta(minutes=5), "reconcile_orphans"),
        # Batch reports stalls and starts as status events with no message (U1), and
        # a run losing its access sends no event at all. Temporal's floor is 1 s.
        Sweep(
            "batch-status-sweep",
            timedelta(seconds=max(settings.poll_interval_seconds, 1)),
            "sweep_batch_status",
        ),
    ]
    if settings.reconcile_interval_seconds > 0:
        rows.append(Sweep("remote-lane-reconcile", reconcile, "reconcile_remote_lanes"))
    if settings.secret_gc_interval_seconds > 0:
        gc_every = timedelta(seconds=max(settings.secret_gc_interval_seconds, 60))
        rows.append(Sweep("secret-gc", gc_every, "collect_orphaned_secrets"))
    if settings.usage_close_enabled:
        # Only the worker can read a lane's phase report; the `ge-billing` job prices
        # what this closes, so its schedule runs after this one.
        rows.append(Sweep("usage-close", timedelta(hours=6), "close_usage_attempts"))
    if settings.harness_release_sync_interval_seconds > 0:
        sync_every = timedelta(
            seconds=max(settings.harness_release_sync_interval_seconds, 60)
        )
        rows.append(Sweep("harness-release-sync", sync_every, "sync_harness_releases"))
    return tuple(rows)


def tick(rows: tuple[Sweep, ...]) -> timedelta:
    """The reconcile's interval: the finest row, never under Temporal's one second."""
    return max(min(row.every for row in rows), timedelta(seconds=1))


def reconcile_input(
    rows: tuple[Sweep, ...],
    deployment: str,
    heartbeat_seconds: float,
    dispatcher_id: str = "",
) -> ReconcileInput:
    """Each row as a tick count, rounded down so it never runs less often than asked."""
    seconds = tick(rows).total_seconds()
    return ReconcileInput(
        tick_seconds=seconds,
        deployment=deployment,
        heartbeat_seconds=heartbeat_seconds,
        dispatcher_id=dispatcher_id,
        wake_every_ticks=max(1, int(DISPATCHER_NUDGE.total_seconds() // seconds)),
        rows=[
            ReconcileRow(
                row.schedule_id,
                max(1, int(row.every.total_seconds() // seconds)),
                row.method,
            )
            for row in rows
        ],
    )


def _schedule(
    rows: tuple[Sweep, ...],
    task_queue: str,
    heartbeat_seconds: float,
    deployment: str,
    dispatcher_id: str,
) -> Schedule:
    """The deployment's one Schedule: a tick every finest-row interval."""
    request = reconcile_input(rows, deployment, heartbeat_seconds, dispatcher_id)
    return Schedule(
        action=ScheduleActionStartWorkflow(
            _WORKFLOW,
            request,
            id=f"reconcile-{deployment}",
            task_queue=task_queue,
        ),
        spec=ScheduleSpec(
            intervals=[
                ScheduleIntervalSpec(every=timedelta(seconds=request.tick_seconds))
            ]
        ),
        # A tick that outlives its interval is skipped, never stacked.
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_schedules(
    client: Client,
    task_queue: str,
    settings: WorkerSettings,
    *,
    deployment: str,
    dispatcher_id: str,
) -> None:
    """Create or update this deployment's one reconcile Schedule, and delete each
    per-row Schedule of this deployment (or a pre-deployment, unsuffixed one)."""
    rows = housekeeping(settings)
    sid = f"reconcile.{deployment}"
    async for entry in await client.list_schedules():
        action = entry.schedule.action if entry.schedule else None
        ours = entry.id.endswith(f".{deployment}") or "." not in entry.id
        if (
            ours
            and isinstance(action, ScheduleListActionStartWorkflow)
            and action.workflow == _ROW_WORKFLOW
        ):
            try:
                await client.get_schedule_handle(entry.id).delete()
            except RPCError as error:
                # Listing lags a delete, so another startup's removal can still show.
                if error.status != RPCStatusCode.NOT_FOUND:
                    raise
            logger.info("schedule %s removed", entry.id)
    schedule = _schedule(
        rows, task_queue, settings.activity_heartbeat_seconds, deployment, dispatcher_id
    )
    try:
        await client.create_schedule(sid, schedule)
    except ScheduleAlreadyRunningError:

        def _replace(_: ScheduleUpdateInput) -> ScheduleUpdate:
            """Bring the existing Schedule to the current rows and tick."""
            return ScheduleUpdate(schedule=schedule)

        await client.get_schedule_handle(sid).update(_replace)
    logger.info(
        "schedule %s every %ss, %d rows", sid, tick(rows).total_seconds(), len(rows)
    )


__all__ = ["Sweep", "ensure_schedules", "housekeeping", "reconcile_input", "tick"]
