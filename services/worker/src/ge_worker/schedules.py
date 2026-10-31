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
        # Claims nothing unless `cli_model_listing_enabled` (the main VM only).
        Sweep("cli-model-listing", timedelta(seconds=30), "list_cli_models"),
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


def schedule_id(sweep: Sweep, deployment: str) -> str:
    """Each deployment's sweeps are its own Schedules, run on its control queue."""
    return f"{sweep.schedule_id}.{deployment}"


def _schedule(
    sweep: Sweep, task_queue: str, heartbeat_seconds: float, deployment: str
) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            _WORKFLOW,
            HousekeepingInput(method=sweep.method, heartbeat_seconds=heartbeat_seconds),
            id=f"housekeeping-{schedule_id(sweep, deployment)}",
            task_queue=task_queue,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=sweep.every)]),
        # A slow sweep is skipped, never stacked behind itself.
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_schedules(
    client: Client, task_queue: str, settings: WorkerSettings, *, deployment: str
) -> None:
    """Create each row's Schedule, bring an existing one to the row, and delete one
    of this deployment's (or a pre-deployment, unsuffixed one) no row names."""
    rows = housekeeping(settings)
    wanted = {schedule_id(sweep, deployment) for sweep in rows}
    async for entry in await client.list_schedules():
        action = entry.schedule.action if entry.schedule else None
        ours = entry.id.endswith(f".{deployment}") or "." not in entry.id
        if (
            ours
            and entry.id not in wanted
            and isinstance(action, ScheduleListActionStartWorkflow)
            and action.workflow == _WORKFLOW
        ):
            await client.get_schedule_handle(entry.id).delete()
            logger.info("schedule %s removed", entry.id)
    for sweep in rows:
        sid = schedule_id(sweep, deployment)
        schedule = _schedule(
            sweep, task_queue, settings.activity_heartbeat_seconds, deployment
        )
        try:
            await client.create_schedule(sid, schedule)
        except ScheduleAlreadyRunningError:

            def _replace(
                _: ScheduleUpdateInput, schedule: Schedule = schedule
            ) -> ScheduleUpdate:
                return ScheduleUpdate(schedule=schedule)

            await client.get_schedule_handle(sid).update(_replace)
        logger.info("schedule %s every %s", sid, sweep.every)


__all__ = ["Sweep", "ensure_schedules", "housekeeping", "schedule_id"]
