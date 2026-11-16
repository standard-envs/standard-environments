"""The housekeeping registry: data rows the deployment's one reconcile loop runs."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from temporalio.client import Client, ScheduleListActionStartWorkflow
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.service import RPCError, RPCStatusCode

from ge_api.settings import ApiSettings
from ge_core.config import IdentitySettings
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.payloads import ReconcileInput, ReconcileRow

logger = logging.getLogger(__name__)

_WORKFLOW = "ReconcileWorkflow"
#: What recurring Schedules used to start (a row each, then a tick); startup deletes
#: them.
_RETIRED_ACTIONS = ("HousekeepingWorkflow", _WORKFLOW)
#: Workflow types no worker registers any longer: startup ends the executions a release
#: left open on its queue (`AnalyzeBoardFollowWorkflow`, 2026-11-12).
_RETIRED_WORKFLOWS = ("AnalyzeBoardFollowWorkflow",)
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


def identity_sync_every(
    api: ApiSettings, identity: IdentitySettings
) -> timedelta | None:
    """The identity sync's cadence, or None while the WorkOS key or client is unset."""
    key = api.workos_api_key
    if key is None or not key.get_secret_value() or not identity.workos_client_id:
        return None
    return timedelta(seconds=api.identity_sync_interval_seconds)


def housekeeping(
    settings: WorkerSettings, identity_sync: timedelta | None = None
) -> tuple[Sweep, ...]:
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
        # One timer over Analyze marks: it retries a rebuild start lost after a commit.
        Sweep("analyze-rebuild-ask", timedelta(minutes=5), "ask_for_analyze_rebuilds"),
        # The one timer over compute usage asks: its consumer's backoff has no ceiling.
        Sweep("compute-usage-asks", timedelta(minutes=5), "wake_compute_usage_asks"),
        # Review: "three more timers" was shown invalid: the display, CLI listing and
        # gateway-sync rows join the one reconcile loop, as `compute-usage-asks` did.
        Sweep(
            "display-preparation-asks",
            timedelta(minutes=5),
            "wake_display_preparation_asks",
        ),
        Sweep("cli-listing-asks", timedelta(minutes=5), "wake_cli_listing_asks"),
        Sweep("gateway-sync-asks", timedelta(minutes=5), "wake_gateway_sync_asks"),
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
    if settings.plugin_trigger_project:
        # A lease keepalive (Code rule 11): Gmail's watch lasts 7 days, renewed daily.
        rows.append(
            Sweep("plugin-trigger-renew", timedelta(days=1), "renew_plugin_triggers")
        )
    if settings.secret_gc_interval_seconds > 0:
        gc_every = timedelta(seconds=max(settings.secret_gc_interval_seconds, 60))
        rows.append(Sweep("secret-gc", gc_every, "collect_orphaned_secrets"))
    if settings.usage_close_enabled:
        # Only the worker can read a lane's phase report; the `ge-billing` job prices
        # what this closes, so its schedule runs after this one.
        rows.append(Sweep("usage-close", timedelta(hours=6), "close_usage_attempts"))
    if identity_sync is not None:
        # Recovers a lost `user.deleted` webhook and fills profiles WorkOS has not sent.
        rows.append(Sweep("workos-identity", identity_sync, "sync_workos_identities"))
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


async def _end_retired_workflows(client: Client, task_queue: str) -> None:
    """Terminate this queue's open executions of a retired type: no worker can run one,
    so a cancel would never be taken, and none holds work of its own."""
    types = ", ".join(f"'{name}'" for name in _RETIRED_WORKFLOWS)
    query = (
        f"TaskQueue = '{task_queue}' AND ExecutionStatus = 'Running'"
        f" AND WorkflowType IN ({types})"
    )
    async for run in client.list_workflows(query):
        handle = client.get_workflow_handle(run.id, run_id=run.run_id)
        try:
            await handle.terminate(reason="workflow type retired")
        except RPCError as error:
            # Another worker's startup can end it between the listing and this call.
            if error.status != RPCStatusCode.NOT_FOUND:
                raise
        logger.info("workflow %s ended: %s is retired", run.id, run.workflow_type)


async def ensure_reconcile(
    client: Client,
    task_queue: str,
    settings: WorkerSettings,
    *,
    deployment: str,
    dispatcher_id: str,
    identity_sync: timedelta | None = None,
) -> None:
    """Delete this deployment's retired recurring Schedules (or a pre-deployment,
    unsuffixed one) and end its retired workflows, then start its one reconcile loop
    or hand the running one the current registry."""
    rows = housekeeping(settings, identity_sync)
    await _end_retired_workflows(client, task_queue)
    async for entry in await client.list_schedules():
        action = entry.schedule.action if entry.schedule else None
        ours = entry.id.endswith(f".{deployment}") or "." not in entry.id
        if (
            ours
            and isinstance(action, ScheduleListActionStartWorkflow)
            and action.workflow in _RETIRED_ACTIONS
        ):
            try:
                await client.get_schedule_handle(entry.id).delete()
            except RPCError as error:
                # Listing lags a delete, so another startup's removal can still show.
                if error.status != RPCStatusCode.NOT_FOUND:
                    raise
            logger.info("schedule %s removed", entry.id)
    request = reconcile_input(
        rows, deployment, settings.activity_heartbeat_seconds, dispatcher_id
    )
    await client.start_workflow(
        _WORKFLOW,
        request,
        id=f"reconcile.{deployment}",
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_signal="configure",
        start_signal_args=[request],
    )
    logger.info(
        "reconcile.%s every %ss, %d rows",
        deployment,
        request.tick_seconds,
        len(rows),
    )


__all__ = ["Sweep", "ensure_reconcile", "housekeeping", "reconcile_input", "tick"]
