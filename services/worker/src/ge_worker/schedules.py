"""The housekeeping registry: data rows the deployment's one reconcile loop runs."""

from __future__ import annotations

import enum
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


class Kind(enum.Flag):
    """What a row waits for; a row holding work of two kinds names both until split."""

    #: A message this system's own write should have delivered: the row re-sends it.
    OWN_EVENT = enum.auto()
    #: A system that sends no message when its state changes.
    OUTSIDE_SYSTEM = enum.auto()
    #: A lease or an expiry with a known time (Code rule 11).
    KNOWN_TIME = enum.auto()


@dataclass(frozen=True)
class Sweep:
    """One registry row: an owner adds a line and a method, never a timer."""

    schedule_id: str
    every: timedelta
    #: A `JobService` method, or one named in the activities' `_ACTIVITY_SWEEPS`.
    method: str
    kind: Kind
    #: One sentence naming the own event, the outside system or the lease.
    reason: str

    def __post_init__(self) -> None:
        """Refuse a row that names no kind or no reason."""
        if not self.kind or not self.reason.strip():
            raise ValueError(
                f"housekeeping row {self.schedule_id} needs a kind and reason"
            )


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
        Sweep(
            "gateway-route-sweep",
            timedelta(minutes=5),
            "sweep_gateway_routes",
            Kind.OWN_EVENT,
            "A finish only marks a judge's key ended; this revokes it.",
        ),
        Sweep(
            "log-context-purge",
            timedelta(minutes=5),
            "purge_log_contexts",
            Kind.OWN_EVENT,
            "A revoke leaves a job's log context to delete.",
        ),
        Sweep(
            "credential-refresh",
            reconcile,
            "refresh_credentials",
            Kind.KNOWN_TIME,
            "A subscription token has a known expiry.",
        ),
        Sweep(
            "human-review-repair",
            timedelta(minutes=1),
            "prepare_human_reviews",
            Kind.OWN_EVENT,
            "A job's finish prepares its reviews; this repairs one it missed.",
        ),
        Sweep(
            "round-registry",
            timedelta(minutes=5),
            "register_completed_rounds",
            Kind.OWN_EVENT,
            "A score that completes a round registers it; this registers a missed one.",
        ),
        # The one timer over compute usage asks: its consumer's backoff has no ceiling.
        Sweep(
            "compute-usage-asks",
            timedelta(minutes=5),
            "wake_compute_usage_asks",
            Kind.OWN_EVENT,
            "An ask's own insert already sends the consumer's notice.",
        ),
        # Review: "three more timers" was shown invalid: the display, CLI listing and
        # gateway-sync rows join the one reconcile loop, as `compute-usage-asks` did.
        Sweep(
            "display-preparation-asks",
            timedelta(minutes=5),
            "wake_display_preparation_asks",
            Kind.OWN_EVENT,
            "A request's own insert already sends the consumer's notice.",
        ),
        Sweep(
            "cli-listing-asks",
            timedelta(minutes=5),
            "wake_cli_listing_asks",
            Kind.OWN_EVENT,
            "A request's own write already sends the consumer's notice.",
        ),
        Sweep(
            "gateway-sync-asks",
            timedelta(minutes=5),
            "wake_gateway_sync_asks",
            Kind.OWN_EVENT,
            "Its consumer's failure wait ignores ask notices on purpose.",
        ),
        Sweep(
            "campaign-reconcile",
            timedelta(minutes=5),
            "reconcile_campaigns",
            Kind.OWN_EVENT | Kind.KNOWN_TIME,
            "Repairs cells a commit missed, and ends claims and starts that expire.",
        ),
        Sweep(
            "image-build-progress",
            timedelta(minutes=1),
            "recover_image_build_progress",
            Kind.OWN_EVENT,
            "A build's finish seals its progress stream; this seals a missed one.",
        ),
        Sweep(
            "automatic-retry-sweep",
            timedelta(minutes=1),
            "sweep_automatic_retries",
            Kind.OWN_EVENT,
            "A job's finish decides its retry; this decides one it skipped.",
        ),
        Sweep(
            "live-preview-sweep",
            timedelta(seconds=30),
            "sweep_live_previews",
            Kind.OWN_EVENT,
            "A job's end retires its preview watcher, on any worker.",
        ),
        # Failure-only retry for a held runner image: no event says a registry is back.
        Sweep(
            "held-preparation-retry",
            timedelta(seconds=30),
            "retry_held_preparation",
            Kind.OUTSIDE_SYSTEM,
            "A registry sends no message when it is back.",
        ),
        Sweep(
            "orphan-reconcile",
            timedelta(minutes=5),
            "reconcile_orphans",
            Kind.OUTSIDE_SYSTEM,
            "A crashed workflow sends no message, so its rows wait to be released.",
        ),
        # Batch reports stalls and starts as status events with no message (U1), and
        # a run losing its access sends no event at all. Temporal's floor is 1 s.
        Sweep(
            "batch-status-sweep",
            timedelta(seconds=max(settings.poll_interval_seconds, 1)),
            "sweep_batch_status",
            Kind.OWN_EVENT | Kind.OUTSIDE_SYSTEM,
            "Batch sends no message on a stall; lost access and deletes are our own.",
        ),
    ]
    if settings.reconcile_interval_seconds > 0:
        rows.append(
            Sweep(
                "remote-lane-reconcile",
                reconcile,
                "reconcile_remote_lanes",
                Kind.OUTSIDE_SYSTEM,
                "Batch and Cloud Run send no message when a run's end event is lost.",
            )
        )
    if settings.plugin_trigger_project:
        # A lease keepalive (Code rule 11): Gmail's watch lasts 7 days, renewed daily.
        rows.append(
            Sweep(
                "plugin-trigger-renew",
                timedelta(days=1),
                "renew_plugin_triggers",
                Kind.KNOWN_TIME,
                "Gmail's watch lasts 7 days.",
            )
        )
    if settings.secret_gc_interval_seconds > 0:
        gc_every = timedelta(seconds=max(settings.secret_gc_interval_seconds, 60))
        rows.append(
            Sweep(
                "secret-gc",
                gc_every,
                "collect_orphaned_secrets",
                Kind.OUTSIDE_SYSTEM,
                "A crash leaves unreferenced vault objects and sends no message.",
            )
        )
    if settings.usage_close_enabled:
        # Only the worker can read a lane's phase report; the `ge-billing` job prices
        # what this closes, so its schedule runs after this one.
        rows.append(
            Sweep(
                "usage-close",
                timedelta(hours=6),
                "close_usage_attempts",
                Kind.OWN_EVENT,
                "A job's finish should close its usage attempts; this closes the rest.",
            )
        )
    if identity_sync is not None:
        # Recovers a lost `user.deleted` webhook and fills profiles WorkOS has not sent.
        rows.append(
            Sweep(
                "workos-identity",
                identity_sync,
                "sync_workos_identities",
                Kind.OUTSIDE_SYSTEM,
                "WorkOS can lose a `user.deleted` webhook.",
            )
        )
    if settings.harness_release_sync_interval_seconds > 0:
        sync_every = timedelta(
            seconds=max(settings.harness_release_sync_interval_seconds, 60)
        )
        rows.append(
            Sweep(
                "harness-release-sync",
                sync_every,
                "sync_harness_releases",
                Kind.OUTSIDE_SYSTEM,
                "The outside registries announce no new release.",
            )
        )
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
