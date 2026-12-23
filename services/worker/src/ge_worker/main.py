"""Worker entrypoint.

    uv run python -m ge_worker.main

Serves the Temporal task queues in `WorkerSettings.serves` until SIGINT or
SIGTERM. Harbor children run in their own session and outlive a stop; each job's
workflow picks its runtime up again on the next start.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Container, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any, Unpack
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client
from temporalio.worker import Worker

from ge_api.db.background import stop_beside
from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.db.tables import Analysis
from ge_api.plugin_inputs import run_reads
from ge_api.services.analyze_rebuild import ask_owed_beside, set_rebuild_starter
from ge_api.services.compute_accounting import compute_accounting_scope
from ge_api.services.gateway_cleanup import (
    ask_cleanup_beside,
    set_gateway_cleanup_starter,
)
from ge_api.services.harness_releases import (
    HarnessCatalogUnavailable,
    cancel_inflight_harness_syncs,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.launch_admission import admission_scope
from ge_api.services.platform_catalogs import PlatformCatalogUnavailable
from ge_api.services.plugin_events import launch_event
from ge_api.services.repo_sources import github_app_config
from ge_api.services.round_registry_ask import (
    ask_marked_beside,
    set_round_registry_starter,
)
from ge_api.services.run_outputs import REMOTE_PHASE_LANES
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.services.score_drain import ask_waiting_beside, set_score_drain_starter
from ge_api.services.stripe_client import StripeClient, stripe_http
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_api.services.transfer_accounting import transfer_accounting_scope
from ge_api.services.worker_wakes import (
    LIVE_CHANNEL,
    QUEUE_CHANNEL,
    STRIPE_USAGE_SUBJECT,
    wait_for_change,
    worker_wakes,
)
from ge_api.settings import ApiSettings, get_api_settings
from ge_api.temporal_client import WORKFLOW_RUNNER, connect_temporal
from ge_core.adapters.factory import Services, build_services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import IdentityBackend, TemporalSettings, get_settings
from ge_core.lanes import host_task_queue
from ge_core.plugin_trigger import TriggerEvent, lazy_worker_token
from ge_core.ports.gateway_cleanup import VAULT, CleanupVersion
from ge_core.process_logging import configure_process_logging, start_cpu_line
from ge_core.runner_code import CodeBundleUnavailable, process_wheels
from ge_core.runner_contract import worker_runner_contract_digest
from ge_worker.activities import (
    JOB_ACTIVITY_PREFIX,
    JobActivities,
    fail_fast,
    fail_fast_causes,
    start_dispatcher,
)
from ge_worker.analyze_rebuild import AnalyzeRebuildActivities
from ge_worker.batch_events import build_event_consumer
from ge_worker.catalog_search import CatalogSearchActivities
from ge_worker.cli_model_listing import run_listing_consumer
from ge_worker.control_lease import (
    ControlLease,
    ControlLeaseHeld,
    ControlLeaseLost,
    acquire_control_lease,
)
from ge_worker.dispatcher_wakes import dispatcher_wakes
from ge_worker.gateway_cleanup import GatewayCleanupActivities
from ge_worker.instance_lock import acquire_instance_locks
from ge_worker.local_supervisors import start_local_supervisors
from ge_worker.plugin_runs import PluginRunActivities, build_plugin_run_deps
from ge_worker.plugin_triggers import build_trigger_consumer, trigger_renewals
from ge_worker.refinement_ends import build_refinement_ends
from ge_worker.registration import (
    QueueRegistration,
    WorkerContext,
    WorkerFactory,
    WorkerOptions,
    WorkerRegistration,
)
from ge_worker.repo_imports import RepoImportActivities
from ge_worker.run_end_events import build_run_end_events
from ge_worker.schedules import ensure_reconcile
from ge_worker.schema_gate import (
    DatabaseSchemaMismatch,
    DatabaseSchemaUnreadable,
    WorkerFailFast,
    WorkerRestartRequired,
    assert_database_schema_current,
)
from ge_worker.score_drain import ScoreDrainActivities
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings, get_worker_settings
from ge_worker.stripe_usage import drain_stripe_usage
from ge_worker.task_qa import TaskQaActivities, wake_expiring_sessions_beside
from ge_worker.trace_conversions import TraceConversionActivities
from ge_worker.verifier_parity import assert_verifier_parity
from ge_worker.watchdog import LoopWatchdog
from ge_worker.workflows.analyze_rebuild import AnalyzeBoardRebuildWorkflow
from ge_worker.workflows.catalog_search import CatalogSearchIndexWorkflow
from ge_worker.workflows.dispatcher import JobDispatcherWorkflow
from ge_worker.workflows.gateway_cleanup import GatewayCleanupWorkflow
from ge_worker.workflows.housekeeping import HousekeepingWorkflow
from ge_worker.workflows.job_workflow import JobWorkflow
from ge_worker.workflows.plugin_run import PluginRunWorkflow
from ge_worker.workflows.preparation_awaiter import PreparationAwaiterWorkflow
from ge_worker.workflows.reconcile import ReconcileWorkflow
from ge_worker.workflows.repo_import import RepoImportWorkflow
from ge_worker.workflows.repo_snapshot import RepoSnapshotWorkflow
from ge_worker.workflows.retry import STEP_RETRY
from ge_worker.workflows.round_registry import RoundRegistryWorkflow
from ge_worker.workflows.score_drain import ScoreDrainWorkflow
from ge_worker.workflows.task_qa import TaskQaWorkflow
from ge_worker.workflows.trace_conversion import TraceConversionWorkflow

logger = logging.getLogger("ge_worker")
_EMPTY_QUEUE = QueueRegistration()


async def run(**options: Unpack[WorkerOptions]) -> None:
    """Serve under a stall watchdog: a loop silent past the heartbeat limit exits."""
    settings = get_worker_settings()
    configure_process_logging(settings.log_level)
    # Temporal already counts this process's activities lost after the same silence.
    watchdog = LoopWatchdog(settings.activity_heartbeat_seconds)
    watchdog.start()
    cpu_line = start_cpu_line()
    try:
        await serve(settings, **options)
    finally:
        cpu_line.set()
        watchdog.stop()


async def _ask_unsourced_listings(
    sessionmaker: async_sessionmaker[AsyncSession],
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Ask each listing pass a part or shape owes; a failure is logged and asked again
    after `_backoff_delay` while the worker serves on, until it succeeds or stops."""
    from ge_api.services.public_benchmarks import ask_unsourced_listings

    attempt = 0
    while True:
        try:
            asked = await ask_unsourced_listings(sessionmaker)
        except Exception as exc:  # noqa: BLE001 -- retried after a failure-only backoff
            # Review finding (PR 1925, an undated 30 s cap, rule 12) does not hold: 30 s
            # is the longest a failed ask waits, it limits no work and ensures a retry
            # every 30 s; doubling without it leaves a listing on the old shape for
            # hours. `_backoff_delay` states the worker's one schedule (rule 3).
            delay = _backoff_delay(attempt)
            logger.warning(
                "unsourced listing ask failed type=%s; retrying in %ss",
                type(exc).__name__,
                delay,
            )
            await sleep(delay)
            attempt += 1
            continue
        logger.info("asked unsourced listing passes listings=%d", asked)
        return


async def _rekey_recent_trials_at_start(
    sessionmaker: async_sessionmaker[AsyncSession],
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Move trials an older release keyed under its digest rule to this release's; a
    failure is logged and the re-key run again after `_backoff_delay`."""
    from ge_api.services.completed_rounds import rekey_recent_trials

    attempt = 0
    while True:
        started = time.monotonic()
        try:
            read, moved = await rekey_recent_trials(sessionmaker)
        except Exception as exc:  # noqa: BLE001 -- retried after a failure-only backoff
            delay = _backoff_delay(attempt)
            logger.warning(
                "recent trial re-key failed type=%s; retrying in %ss",
                type(exc).__name__,
                delay,
            )
            await sleep(delay)
            attempt += 1
            continue
        logger.info(
            "re-keyed recent trials read=%d moved=%d ms=%d",
            read,
            moved,
            (time.monotonic() - started) * 1000,
        )
        return


async def _reconcile_campaigns_at_start(
    service: JobService,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Run one full campaign and comparison recovery pass at start; retry failures
    after `_backoff_delay` without delaying control consumers."""
    attempt = 0
    while True:
        try:
            published = await service.reconcile_campaigns()
        except Exception as exc:  # noqa: BLE001 -- retried after a failure-only backoff
            delay = _backoff_delay(attempt)
            logger.warning(
                "campaign reconcile at start failed type=%s; retrying in %ss",
                type(exc).__name__,
                delay,
            )
            await sleep(delay)
            attempt += 1
            continue
        logger.info("reconciled campaigns at start published=%d", published)
        return


async def _sync_workos_identities_at_start(
    service: JobService,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Run one full WorkOS identity sync at start; retry failures on backoff."""
    attempt = 0
    while True:
        try:
            synced = await service.sync_workos_identities()
        except Exception as exc:  # noqa: BLE001 -- retried after a failure-only backoff
            delay = _backoff_delay(attempt)
            logger.warning(
                "workos identity sync at start failed type=%s; retrying in %ss",
                type(exc).__name__,
                delay,
            )
            await sleep(delay)
            attempt += 1
            continue
        logger.info("synced workos identities at start count=%d", synced)
        return


async def _sync_platform_catalogs_at_start(
    service: JobService,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Store each public list and gateway listing at start; only an unread list is
    asked again, after `_backoff_delay`."""
    attempt = 0
    pending: tuple[str, ...] | None = None
    while True:
        try:
            changed = await service.sync_platform_catalogs(pending)
        except Exception as exc:  # noqa: BLE001 -- retried after a failure-only backoff
            failed: tuple[str, ...] = ()
            reason = ""
            if isinstance(exc, PlatformCatalogUnavailable):
                failed = tuple(pid for pid in exc.failed if pid not in exc.empty)
                reason = str(exc)
                # Review (a booting gateway's empty list needs a retry) does not hold:
                # STA-1469 asks for none and the stored row stays; by answer size, none
                # of the CheaperInference failures read on 2026-12-23 was an empty list.
                # A Refresh or the next worker start reads the list again.
                if exc.empty and not failed:
                    logger.warning(
                        "platform catalog sync at start not retried, "
                        "stored rows kept: %s",
                        reason,
                    )
                    return
            if failed:
                pending = failed
            delay = _backoff_delay(attempt)
            logger.warning(
                "platform catalog sync at start failed type=%s failed=%s reason=%s; "
                "retrying in %ss",
                type(exc).__name__,
                failed,
                reason,
                delay,
            )
            await sleep(delay)
            attempt += 1
            continue
        logger.info("synced platform catalogs at start changed=%d", changed)
        return


async def _sync_harness_releases_at_start(
    service: JobService,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Refresh every harness once; retry only failed feeds after backoff."""
    attempt = 0
    pending: tuple[str, ...] | None = None
    while True:
        try:
            changed = await service.sync_harness_releases(pending)
        except Exception as exc:  # noqa: BLE001 -- retried only on failure
            failed = exc.failed if isinstance(exc, HarnessCatalogUnavailable) else ()
            if failed:
                pending = failed
            delay = _backoff_delay(attempt)
            logger.warning(
                "harness release sync failed type=%s failed=%s; retrying in %ss",
                type(exc).__name__,
                failed,
                delay,
            )
            await sleep(delay)
            attempt += 1
            continue
        logger.info("synced harness releases at start count=%d", changed)
        return


async def _drain_automatic_retries(
    service: JobService,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Drain stranded decisions past held or unavailable sources; wait for locks
    in Postgres and use a timer only for failures."""
    assert STEP_RETRY.maximum_interval is not None
    alert_after = STEP_RETRY.maximum_interval.total_seconds()
    started = time.monotonic()
    failed_attempt = batches = decided = held_retried = failed_wait = 0
    held_sources: set[UUID] = set()
    deferred_sources: set[UUID] = set()
    waiting = False
    backoff_kind: str | None = None
    delay = 0
    while True:
        if backoff_kind is not None:
            await sleep(delay)
            failed_wait += delay
            failed_attempt += 1
            if backoff_kind == "batch" and waiting:
                # After a failed waiting call the next batch decides sources whose
                # locks freed, and deferred sources return with them.
                held_sources.clear()
                deferred_sources.clear()
                waiting = False
            elif backoff_kind == "deferred":
                # Review: after a re-deferral the next batch excludes that source and
                # decides other due sources before sleeping, so it is not extra work;
                # it costs one batch read per failure-only backoff wait.
                deferred_sources.clear()
            backoff_kind = None
        try:
            if waiting:
                # Review: unnamed batches already pass this set as their exclusion, and
                # a named call decides at most a batch's limit of it; no incident has
                # needed a cap on its size (Code rule 12).
                result = await service.automatic_retry_batch(
                    source_job_ids=tuple(held_sources)
                )
            else:
                result = await service.automatic_retry_batch(
                    exclude_source_job_ids=tuple(held_sources | deferred_sources)
                )
        except Exception as exc:  # noqa: BLE001 -- retry failed batches
            delay = _backoff_delay(failed_attempt)
            level = logging.ERROR if failed_wait >= alert_after else logging.WARNING
            logger.log(
                level,
                "automatic retry batch failed type=%s; retrying in %ss",
                type(exc).__name__,
                delay,
                exc_info=level == logging.ERROR,
            )
            backoff_kind = "batch"
            continue
        batches += 1
        decided += len(result.sources)
        new_deferred = set(result.deferred) - deferred_sources
        deferred_sources.update(result.deferred)
        if waiting:
            if not deferred_sources:
                failed_wait = failed_attempt = 0
            # Review: no hot loop. That call ran once its sources' locks were free.
            # A batch holds back a due source only for a lock it skipped, and the next
            # waiting call queues on that lock. A source decided elsewhere is no longer
            # due, so neither call selects it.
            held_retried += len(held_sources.intersection(result.sources))
            held_sources.clear()
            waiting = False
            continue
        held_sources.update(result.held)
        if not held_sources and not deferred_sources:
            # Persistent held or deferred sources keep the backoff escalating.
            failed_wait = failed_attempt = 0
        if result.sources and held_sources:
            logger.info(
                "automatic retry startup progress_past_held=%s held=%s",
                len(result.sources),
                len(held_sources),
            )
        if (
            result.evaluated
            or result.sources
            or result.held
            or result.decided_elsewhere
            or new_deferred
        ):
            continue
        if held_sources:
            waiting = True
            continue
        if deferred_sources:
            delay = _backoff_delay(failed_attempt)
            level = logging.ERROR if failed_wait >= alert_after else logging.WARNING
            logger.log(
                level,
                "automatic retry backing off deferred=%d; retrying in %ss",
                len(deferred_sources),
                delay,
            )
            backoff_kind = "deferred"
            continue
        logger.info(
            "automatic retry startup drain complete decided=%s held_retried=%s "
            "batches=%s elapsed_seconds=%.3f",
            decided,
            held_retried,
            batches,
            time.monotonic() - started,
        )
        return


async def _supervise_automatic_retry_drain(
    service: JobService,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """Restart a drain that exits unexpectedly, with failure-only backoff."""
    assert STEP_RETRY.maximum_interval is not None
    attempt = waited = 0
    while True:
        try:
            await _drain_automatic_retries(service, sleep=sleep)
            return
        except Exception as exc:  # noqa: BLE001 -- restart the failed drain
            delay = _backoff_delay(attempt)
            level = (
                logging.ERROR
                if waited >= STEP_RETRY.maximum_interval.total_seconds()
                else logging.WARNING
            )
            logger.log(
                level,
                "automatic retry drain stopped type=%s; restarting in %ss",
                type(exc).__name__,
                delay,
                exc_info=level == logging.ERROR,
            )
            await sleep(delay)
            waited += delay
            attempt += 1


async def _supervise_stripe_usage_drain(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: WorkerSettings,
    stop: asyncio.Event,
) -> None:
    """Recover on start, then wait for a committed wake or failed row's deadline."""
    async with stripe_http(settings.stripe_meter_secret_key.get_secret_value()) as http:
        stripe = StripeClient(http)
        with worker_wakes.subscription((STRIPE_USAGE_SUBJECT,)) as changed:
            failure_delay = 1.0
            while not stop.is_set():
                changed.clear()
                try:
                    due = await drain_stripe_usage(
                        sessionmaker, stripe, settings.stripe_meter_event_name, stop
                    )
                except SQLAlchemyError as exc:
                    logger.warning(
                        "Stripe usage drain database error type=%s", type(exc).__name__
                    )
                    await wait_for_change(changed, stop, failure_delay)
                    failure_delay *= 2
                else:
                    failure_delay = 1.0
                    delay = (
                        None
                        if due is None
                        else max(0.0, (due - datetime.now(UTC)).total_seconds())
                    )
                    await wait_for_change(changed, stop, delay)


# polling-allowed: retry _prepare_runner_images_at_start failure-only backoff
async def _prepare_runner_images_at_start(
    service: JobService, stop: asyncio.Event
) -> None:
    """Retry held-image recovery and readiness while the worker serves."""
    recovered = False
    delay = 0.0
    while not stop.is_set():
        if not recovered:
            try:
                await service.recover_held_preparations()
            except Exception as exc:  # noqa: BLE001 -- retry failed startup recovery
                logger.warning("held image recovery failed type=%s", type(exc).__name__)
            else:
                recovered = True
        if recovered and (stop.is_set() or not await service.prepare_runner_images()):
            return
        # Keep this wait uncapped until a measured incident needs a limit.
        delay += STEP_RETRY.initial_interval.total_seconds()
        try:
            async with asyncio.timeout(delay):
                await stop.wait()
        except TimeoutError:
            continue
        return


async def _register(
    resources: contextlib.AsyncExitStack,
    factory: WorkerFactory | None,
    context: WorkerContext,
) -> WorkerRegistration:
    """Acquire the caller's resources once, before constructing any Temporal worker."""
    if factory is None:
        return WorkerRegistration()
    return await resources.enter_async_context(factory(context))


async def _consume(
    consumer: Callable[[asyncio.Event], Awaitable[None]], stop: asyncio.Event
) -> None:
    """Invoke the consumer inside its supervised task."""
    await consumer(stop)


async def serve(settings: WorkerSettings, **options: Unpack[WorkerOptions]) -> None:
    """Bind admission and accounting before starting tasks for any queue scope."""
    # Standalone `usage_backfill` stays public-only until STA-1049-PRIVATE's
    # entrypoint binds its policy, per ADR-0062; `serve` covers worker tasks.
    with (
        admission_scope(options.get("launch_admission")),
        compute_accounting_scope(options.get("compute_accounting")),
        transfer_accounting_scope(options.get("transfer_accounting")),
    ):
        await _serve(settings, **options)


async def _serve(settings: WorkerSettings, **options: Unpack[WorkerOptions]) -> None:
    """Start the worker: take the queue locks, check the schema and serve its queues; a
    control worker also asks, once per start, each listing pass a part or shape owes."""
    if not settings.kinds:
        raise WorkerFailFast("GE_WORKER_KINDS is empty; a worker must name its kinds")
    # Job queues, the dispatcher and its sweeps are this deployment's alone.
    temporal = get_settings().job_temporal
    queues = served_queues(settings, temporal, get_settings().runner_work_dir)
    # The score worker alone runs no job, so it builds no runner services.
    factory = options.get("factory")
    if set(queues) == {"scores"}:
        if factory is None:
            await serve_scores(settings, temporal, queues["scores"])
        else:
            await serve_scores(settings, temporal, queues["scores"], factory)
        return
    # Before any database work: a second process on one host queue races the
    # first on its output trees.
    locks = acquire_instance_locks(
        get_settings().runner_work_dir, locked_queues(queues)
    )

    resources = contextlib.AsyncExitStack()
    lease: ControlLease | None = None
    listener: TaskShareAuthorizationListener | None = None
    try:
        database = database_settings(settings, get_api_settings())
        sessionmaker = get_sessionmaker(database)
        await assert_database_schema_current(sessionmaker)
        listener = TaskShareAuthorizationListener(
            database.required_database_url(),
            cloud_sql_instance=database.cloud_sql_instance,
            cloud_sql_impersonate=database.cloud_sql_impersonate,
            channels={
                LIVE_CHANNEL: worker_wakes.receive,
                QUEUE_CHANNEL: worker_wakes.receive,
            },
            on_reconnect=(worker_wakes.resync,),
            on_disconnect=(worker_wakes.disconnect,),
        )
        await listener.start()
        if listener.connected:
            # Initial connect skips reconnect callbacks; the wake test covers it.
            worker_wakes.resync()
        # One control worker per deployment, on any host: two race on Studio loads.
        if "control" in queues:
            lease = await acquire_control_lease(
                database.required_database_url(),
                get_settings().deployment,
                on_lost=_stop_on,
                cloud_sql_instance=database.cloud_sql_instance,
                cloud_sql_impersonate=database.cloud_sql_impersonate,
            )
        # Before any queue is polled: a judge the platform accepts and the verifier
        # cannot run costs a whole trajectory before anything notices (job 3990fc52).
        await assert_verifier_parity(settings.verifier_image)

        provider = None
        oidc_factory = options.get("oidc_factory")
        if (
            oidc_factory is not None
            and get_settings().identity.backend is IdentityBackend.OIDC
        ):
            provider = await resources.enter_async_context(
                oidc_factory(get_settings(), database, sessionmaker)
            )
        services = build_services(
            oidc_provider=provider,
            principal_repository=DatabasePrincipalRepository(sessionmaker)
            if provider is None
            else None,
            handle_store=PostgresHandleStore(sessionmaker),
        )
        await warm_runner_code(services.runners)
        service = JobService(sessionmaker, services, settings, control_lease=lease)
        resources.push_async_callback(service.close)
        await service.publish_runner_policy()
        client = await connect_temporal(temporal)
        registration = await _register(
            resources, factory, WorkerContext(settings, sessionmaker, client, services)
        )
        control = registration if "control" in queues else WorkerRegistration()
        set_rebuild_starter(
            TemporalDatasetWorkflowClient(temporal, client=client).start_analyze_rebuild
        )
        set_score_drain_starter(
            TemporalDatasetWorkflowClient(temporal, client=client).start_score_drain
        )
        set_gateway_cleanup_starter(
            TemporalDatasetWorkflowClient(temporal, client=client).start_gateway_cleanup
        )
        set_round_registry_starter(
            TemporalDatasetWorkflowClient(temporal, client=client).start_round_registry
        )
        activities = JobActivities(
            service,
            client,
            temporal,
            recovery=control.recovery,
            identity_recovery=control.identity_recovery,
            usage_delivery_recovery=control.usage_delivery_recovery,
            host_queue=host_queue_for(
                settings, temporal, get_settings().runner_work_dir
            ),
        )
        imports = RepoImportActivities(
            sessionmaker,
            services.storage,
            github_app_config(get_api_settings()),
            services.settings.identity.api_key_prefix,
        )
        plugin_deps = await build_plugin_run_deps(
            settings,
            services,
            run_reads(services, get_api_settings()),
            sessionmaker,
            service.model_catalogs,
        )
        # The reconcile lists this job's executions to catch an end no event reported.
        service.cloud_run_jobs = plugin_deps.jobs if plugin_deps is not None else None
        if "control" in queues:
            service.refinement_ends = await build_refinement_ends(
                settings, services.settings, sessionmaker
            )
        plugin_runs = PluginRunActivities(
            plugin_deps,
            client,
            temporal.control_task_queue,
            sessionmaker,
            services.settings.deployment,
        )
        catalog_search = CatalogSearchActivities(
            sessionmaker,
            services.storage,
            services.settings.data_dir / "catalog-search-build",
        )
        analyze_rebuild = AnalyzeRebuildActivities(sessionmaker)
        task_qa = TaskQaActivities(
            plugin_deps,
            client,
            temporal.control_task_queue,
            services.settings.deployment,
            settings.task_qa_api_url,
            sessionmaker,
        )
        trace_conversions = TraceConversionActivities(
            plugin_deps,
            client,
            temporal.control_task_queue,
            services.settings.deployment,
            sessionmaker,
        )
        # Review (test serve's registration of this activity) does not hold: serve
        # needs a lease, a listener and Temporal, so a test would stub all of them to
        # check one list; `_worker`'s test pins the control worker's workflows.
        gateway_cleanup = GatewayCleanupActivities(service)
        workers = [
            _score_worker(
                client,
                queue,
                settings,
                sessionmaker,
                registration.queues.get(scope, _EMPTY_QUEUE),
            )
            if scope == "scores"
            else _worker(
                client,
                scope,
                queue,
                activities,
                settings,
                imports.all(),
                [
                    *plugin_runs.all(),
                    *task_qa.all(),
                    *trace_conversions.all(),
                    *analyze_rebuild.all(),
                    *catalog_search.all(),
                    *gateway_cleanup.all(),
                ],
                registration.queues.get(scope, _EMPTY_QUEUE),
            )
            for scope, queue in queues.items()
        ]
        if "control" in queues:
            await ensure_reconcile(
                client,
                temporal.control_task_queue,
                settings,
                deployment=get_settings().deployment,
                dispatcher_id=temporal.dispatcher_workflow_id,
            )
            await start_dispatcher(
                client, temporal, settings.activity_heartbeat_seconds
            )
    except BaseException:
        # A failed start holds neither the lease nor the flocks it took.
        set_score_drain_starter(None)
        set_gateway_cleanup_starter(None)
        set_round_registry_starter(None)
        try:
            await resources.aclose()
        finally:
            if listener is not None:
                await listener.close()
            if lease is not None:
                await lease.release()
            locks.release()
            await dispose_engine()
        raise

    from ge_api.services.agent_verdict_rows import agent_verdict_rows
    from ge_api.services.behind_fork_state import behind_fork_asks
    from ge_api.services.board_keys import page_key_asks
    from ge_api.services.campaign_expiry import campaign_expiries
    from ge_api.services.campaign_follow_asks import campaign_follows
    from ge_api.services.cli_evidence_storage import build_private_evidence_storage
    from ge_api.services.comparison_asks import comparison_asks
    from ge_api.services.compute_usage_stored import compute_usage_stored
    from ge_api.services.credential_display_deadlines import (
        credential_display_deadlines,
    )
    from ge_api.services.display_preparation import run_display_preparation
    from ge_api.services.invitation_expiry import invitation_expiries
    from ge_api.services.reader_changes import reader_change_asks
    from ge_api.services.relay_lapses import relay_lapses
    from ge_api.services.run_group_summaries import run_group_summaries
    from ge_api.services.run_list_rows import run_list_rows
    from ge_api.services.score_projection import project_queued
    from ge_api.services.se_key_access import run_gateway_sync
    from ge_api.services.trace_metrics_refresh import refresh_stale_metrics
    from ge_api.services.trial_records import refresh_stale_records
    from ge_api.services.vault_endpoint_rows import vault_endpoint_rows
    from ge_worker.call_record_deletion import (
        run_record_work,
        settle_storage_work,
    )

    async def handle_record_work(
        session: AsyncSession, kind: str, subject: str
    ) -> None:
        """Settle record work as the configured worker without blocking key sync."""
        await settle_storage_work(session, kind, subject, settings, services.settings)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    logger.info("worker starting queues=%s kinds=%s", queues, settings.kinds)
    os.environ.pop("GE_WORKER_RESTART_ATTEMPT", None)
    try:
        async with contextlib.AsyncExitStack() as stack:
            for worker in workers:
                await stack.enter_async_context(worker)
            # One protected-evidence store for every consumer that reads trials: the
            # control sweeps, and the review preparation a job's finish step starts.
            evidence = (
                build_private_evidence_storage(
                    get_settings(), get_api_settings(), services.storage
                )
                if queues.keys() & {"control", "finish"}
                else None
            )
            service.evidence_storage = evidence
            preparation = (
                asyncio.create_task(
                    run_display_preparation(
                        sessionmaker,
                        services.storage,
                        services.secrets,
                        stop,
                        service._lane_output_storage,
                        evidence,
                    )
                )
                if "control" in queues
                else None
            )
            dispatcher = (
                asyncio.create_task(
                    dispatcher_wakes(
                        activities.wake_dispatcher, get_settings().deployment, stop
                    )
                )
                if "control" in queues
                else None
            )
            summaries = (
                asyncio.create_task(run_group_summaries(sessionmaker, stop))
                if "control" in queues
                else None
            )
            follows = (
                asyncio.create_task(campaign_follows(sessionmaker, stop))
                if "control" in queues
                else None
            )
            measures = (
                asyncio.create_task(comparison_asks(sessionmaker, stop))
                if "control" in queues
                else None
            )
            page_keys = (
                asyncio.create_task(page_key_asks(sessionmaker, stop))
                if "control" in queues
                else None
            )
            reader_changes = (
                asyncio.create_task(reader_change_asks(sessionmaker, stop))
                if "control" in queues
                else None
            )
            behind_forks = (
                asyncio.create_task(behind_fork_asks(sessionmaker, stop))
                if "control" in queues
                else None
            )
            expiries = (
                asyncio.create_task(campaign_expiries(sessionmaker, stop))
                if "control" in queues
                else None
            )
            credential_displays = (
                asyncio.create_task(credential_display_deadlines(sessionmaker, stop))
                if "control" in queues
                else None
            )
            endpoint_displays = (
                asyncio.create_task(vault_endpoint_rows(sessionmaker, stop))
                if "control" in queues
                else None
            )
            relay_lapse_checks = (
                asyncio.create_task(relay_lapses(sessionmaker, stop))
                if "control" in queues
                else None
            )
            expiry_consumers = control.invitation_expiries
            if expiry_consumers is None:
                expiry_consumers = (
                    ("invitation expiries", partial(invitation_expiries, sessionmaker)),
                )
            agent_verdicts = (
                asyncio.create_task(
                    agent_verdict_rows(
                        sessionmaker,
                        stop,
                        catalogs=service.model_catalogs,
                        settings=services.settings,
                        model_catalogs=get_api_settings().credential_model_catalogs,
                        gateway_available=services.gateway_route_lifecycle is not None,
                    )
                )
                if "control" in queues
                else None
            )
            usage = (
                asyncio.create_task(
                    compute_usage_stored(
                        sessionmaker,
                        stop,
                        spend_alert_threshold_cents=(
                            int(settings.spend_alert_usd * 100)
                            if settings.usage_close_enabled
                            else None
                        ),
                    )
                )
                if "control" in queues
                and control.compute_usage_stored is None
                and (settings.usage_close_enabled or not database.cloud_sql_instance)
                else None
            )
            stripe_usage = None
            if "control" in queues and control.usage_delivery_consumers is None:
                if settings.stripe_usage_enabled:
                    stripe_usage = asyncio.create_task(
                        _supervise_stripe_usage_drain(sessionmaker, settings, stop)
                    )
                else:
                    logger.info(
                        "Stripe usage disabled: configure worker meter key and name"
                    )
            run_ends = (
                build_run_end_events(
                    get_api_settings(), services.settings, sessionmaker
                )
                if "control" in queues
                else None
            )
            run_end_events = (
                asyncio.create_task(run_ends.run(stop))
                if run_ends is not None
                else None
            )
            # No reader yet by design: stacked pull requests add them, and the rows
            # must be built and current before any reader serves from them.
            run_rows = (
                asyncio.create_task(run_list_rows(sessionmaker, stop))
                if "control" in queues
                else None
            )
            # Saved-key edits and SE key stops reach the gateway from their own asks.
            gateway_sync = (
                asyncio.create_task(
                    run_gateway_sync(
                        sessionmaker,
                        services.gateway_route_lifecycle,
                        services.secrets,
                        stop,
                        byok_enabled=services.settings.cheaperinference_byok_enabled,
                    )
                )
                if "control" in queues and services.gateway_route_lifecycle is not None
                else None
            )
            record_work = (
                asyncio.create_task(
                    run_record_work(sessionmaker, stop, handle_record_work)
                )
                if "control" in queues
                else None
            )
            listings = (
                asyncio.create_task(
                    run_listing_consumer(
                        sessionmaker,
                        service.list_cli_models,
                        stop,
                        start=service.request_stale_cli_lists,
                        lanes=settings.cli_model_listing_concurrency,
                    )
                )
                if "control" in queues and service.cli_model_listing_enabled
                else None
            )
            # Provider events set a row's look and wake its workflow; with no
            # subscription configured the provider reconcile finds every change.
            events = (
                await build_event_consumer(
                    settings,
                    services.settings,
                    sessionmaker,
                    activities.wake,
                    service.refinement_ends,
                )
                if "control" in queues
                else None
            )
            provider_events = (
                asyncio.create_task(events.run(stop)) if events is not None else None
            )
            # A triggered plugin's messages start its runs; with no project set, none.
            triggers = (
                await build_trigger_consumer(
                    settings,
                    services.settings,
                    sessionmaker,
                    partial(
                        _launch_event,
                        services,
                        get_api_settings(),
                        service.model_catalogs,
                    ),
                )
                if "control" in queues
                else None
            )
            plugin_triggers = (
                asyncio.create_task(triggers.run(stop))
                if triggers is not None
                else None
            )
            trigger_renewal_task = (
                asyncio.create_task(
                    trigger_renewals(
                        sessionmaker,
                        stop,
                        project=settings.plugin_trigger_project,
                        token=lazy_worker_token(
                            services.settings.gcpbatch.worker_service_account or ""
                        ),
                    )
                )
                if "control" in queues and settings.plugin_trigger_project
                else None
            )
            # One pass per start: score changes an older release or a migration left
            # queued, and failed projections a new release may now project.
            score_leftovers = (
                asyncio.create_task(project_queued(sessionmaker))
                if "scores" in queues
                else None
            )
            # Once the projection above ends, start each owner whose rebuild
            # start a dead process lost.
            # Review (PR 04, no serve() start-pass test): Tests rule 8 rules it out, as
            # serve() builds ~20 services first and a test would check stubs; the score
            # worker's wiring test and the API and orchestrator shutdown tests hold it.
            ask_owed_beside(sessionmaker, score_leftovers)
            # Start the drain if a dead process lost its start and a change still waits.
            # Review (PR 04a, no serve() test of this call): as for the pass above,
            # Tests rule 8 rules it out; the API and orchestrator startup tests hold it.
            ask_waiting_beside(sessionmaker, score_leftovers)
            # Clean up if a dead process lost its ask after a revoke, a key release or a
            # replaced secret.
            ask_cleanup_beside(*_start_cleanup_targets(queues))
            # Register rounds if a dead process lost its ask and a mark still waits.
            # Review (PR 2872, no serve() test of this call): as for the passes above,
            # Tests rule 8 rules it out; the same call is tested in the API lifespan and
            # in the dataset worker's run().
            ask_marked_beside(sessionmaker)
            if "control" in queues:
                wake_expiring_sessions_beside(service, activities.wake_task_qa)
            start_local_supervisors(service, queues, activities.wake)
            passes: dict[asyncio.Task[None], str] = {}

            def start_pass[**P](
                name: str,
                callback: Callable[P, Awaitable[object]],
                /,
                *args: P.args,
                **kwargs: P.kwargs,
            ) -> None:
                """Track each one-shot task independently, even with duplicate names."""

                async def invoke() -> None:
                    """Invoke the callback inside the supervised task."""
                    await callback(*args, **kwargs)

                passes[asyncio.create_task(invoke())] = name

            if "control" in queues:
                start_pass(
                    "automatic retry decisions",
                    _supervise_automatic_retry_drain,
                    service,
                )
                start_pass(
                    "campaign reconcile at start",
                    _reconcile_campaigns_at_start,
                    service,
                )
                identity_startup = control.identity_startup
                if identity_startup is None:
                    identity_startup = (
                        (
                            "workos identity sync at start",
                            partial(_sync_workos_identities_at_start, service),
                        ),
                    )
                for name, callback in identity_startup:
                    start_pass(name, callback)
                start_pass(
                    "runner image preparation",
                    _prepare_runner_images_at_start,
                    service,
                    stop,
                )
                start_pass(
                    "platform catalog sync", _sync_platform_catalogs_at_start, service
                )
                # Review (2026-12-07): Code 10 forbids polling npm for withdrawals.
                # They change defaults, not exact catalog admission. Startup and
                # admin Refresh resync the catalog.
                start_pass(
                    "harness release sync", _sync_harness_releases_at_start, service
                )
                start_pass(
                    "unsourced listing asks", _ask_unsourced_listings, sessionmaker
                )
                for label, refresh in (
                    ("trace metrics refresh", refresh_stale_metrics),
                    (
                        "trial records refresh",
                        partial(refresh_stale_records, secrets=services.secrets),
                    ),
                ):
                    start_pass(
                        label,
                        refresh,
                        sessionmaker,
                        storage=services.storage,
                        lane_output_storage=service._lane_output_storage,
                        original_storage=evidence,
                    )
                for name, callback in control.startup:
                    start_pass(name, callback)

            # Review finding shown invalid (2026-11-27): a sweep that takes a dataset's
            # mark before this pass commits leaves nothing stale. Each moved trial's
            # family projection marks its datasets again in the commit that projects it.

            # Every job worker keys trials, including those left by old workers.
            start_pass(
                "recent trial re-key", _rekey_recent_trials_at_start, sessionmaker
            )

            stopped = asyncio.create_task(stop.wait())
            failed = asyncio.create_task(fail_fast.wait())
            consumers = [
                (name, task)
                for name, task in (
                    ("display preparation", preparation),
                    ("dispatcher wake", dispatcher),
                    ("cli listing", listings),
                    ("run group summary", summaries),
                    ("campaign follow", follows),
                    ("comparison ask", measures),
                    ("page key ask", page_keys),
                    ("reader change ask", reader_changes),
                    ("behind fork ask", behind_forks),
                    ("campaign expiry", expiries),
                    ("credential display deadlines", credential_displays),
                    ("endpoint displays", endpoint_displays),
                    ("relay lapses", relay_lapse_checks),
                    ("agent verdicts", agent_verdicts),
                    ("compute usage", usage),
                    ("Stripe usage", stripe_usage),
                    ("run-end events", run_end_events),
                    ("run list rows", run_rows),
                    ("gateway sync", gateway_sync),
                    ("gateway call records", record_work),
                    ("plugin trigger renewals", trigger_renewal_task),
                )
                if task is not None
            ]
            extra_consumers = [
                (name, asyncio.create_task(_consume(consume, stop)))
                for name, consume in (
                    *(expiry_consumers if "control" in queues else ()),
                    *(control.usage_delivery_consumers or ()),
                    *(control.compute_usage_stored or ()),
                    *control.consumers,
                )
            ]
            consumers.extend(extra_consumers)
            watched: set[asyncio.Task[Any]] = {stopped, failed}
            watched.update(task for _, task in consumers)
            try:
                while True:
                    completed, _pending = await asyncio.wait(
                        watched | passes.keys(), return_when=asyncio.FIRST_COMPLETED
                    )
                    for finished_pass in completed & passes.keys():
                        label = passes.pop(finished_pass)
                        if finished_pass.cancelled():
                            raise WorkerFailFast(f"{label} startup pass was cancelled")
                        finished_pass.result()
                    if completed & watched:
                        break
                for name, consumer in consumers:
                    if consumer in completed and not stop.is_set():
                        if consumer.cancelled():
                            raise WorkerFailFast(f"{name} consumer was cancelled")
                        consumer.result()
                        raise WorkerFailFast(f"{name} consumer stopped unexpectedly")
            finally:
                stop.set()
                if credential_displays is not None:
                    credential_displays.cancel()
                if fail_fast.is_set():
                    if stripe_usage is not None:
                        stripe_usage.cancel()
                    for _, task in extra_consumers:
                        task.cancel()
                await listener.close()
                for label, pass_task in (
                    ("score projection of queued changes", score_leftovers),
                    *((label, task) for task, label in passes.items()),
                    ("provider events", provider_events),
                    ("plugin triggers", plugin_triggers),
                ):
                    if pass_task is None:
                        continue
                    pass_task.cancel()
                    finished = await asyncio.gather(pass_task, return_exceptions=True)
                    if isinstance(finished[0], Exception):
                        logger.warning(
                            "%s failed type=%s", label, type(finished[0]).__name__
                        )
                stopped.cancel()
                failed.cancel()
                await asyncio.gather(stopped, failed, return_exceptions=True)
                outcomes = await wind_down((task for _, task in consumers), workers)
            for outcome in outcomes:
                if isinstance(outcome, Exception):
                    raise outcome
        if fail_fast_causes:
            # Another process, or this one restarted, retries the activity.
            raise fail_fast_causes[0]
    finally:
        set_score_drain_starter(None)
        set_gateway_cleanup_starter(None)
        set_round_registry_starter(None)
        if not listener.closed:
            await listener.close()
        await cancel_inflight_harness_syncs()
        try:
            await resources.aclose()
        finally:
            # The start pass and every background start end before the engine does.
            await stop_beside()
            await dispose_engine()
            if lease is not None:
                await lease.release()
            locks.release()
        logger.info("worker stopped")


async def _launch_event(
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService | None,
    session: AsyncSession,
    name: str,
    event: TriggerEvent,
) -> Analysis:
    """Start one run of plugin *name* for a trigger's *event*, in *session*."""
    return await launch_event(session, services, api, catalogs, name, event)


async def serve_scores(
    settings: WorkerSettings,
    temporal: TemporalSettings,
    queue: str,
    factory: WorkerFactory | None = None,
) -> None:
    """Serve the score queue alone until stopped, after one pass over what is queued."""
    from ge_api.services.score_projection import project_queued

    sessionmaker = get_sessionmaker(database_settings(settings, get_api_settings()))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await assert_database_schema_current(sessionmaker)
        client = await connect_temporal(temporal)
        # A family it projects marks boards, and a removal starts their rebuild.
        set_rebuild_starter(
            TemporalDatasetWorkflowClient(temporal, client=client).start_analyze_rebuild
        )
        # A family it projects marks its datasets, and that commit asks for a pass.
        set_round_registry_starter(
            TemporalDatasetWorkflowClient(temporal, client=client).start_round_registry
        )
        logger.info("score worker starting queue=%s", queue)
        async with contextlib.AsyncExitStack() as resources:
            registration = await _register(
                resources, factory, WorkerContext(settings, sessionmaker, client)
            )
            await resources.enter_async_context(
                _score_worker(
                    client,
                    queue,
                    settings,
                    sessionmaker,
                    registration.queues.get("scores", _EMPTY_QUEUE),
                )
            )
            # No re-key here: this worker keys no trial, and with no drain starter its
            # commit would project every moved family under the re-key's lock.
            leftovers = asyncio.create_task(project_queued(sessionmaker))
            # Once the projection above ends, start each owner whose rebuild
            # start a dead process lost.
            ask_owed_beside(sessionmaker, leftovers)
            try:
                await stop.wait()
            finally:
                leftovers.cancel()
                finished = await asyncio.gather(leftovers, return_exceptions=True)
                if isinstance(finished[0], Exception):
                    logger.warning(
                        "score projection of queued changes failed type=%s",
                        type(finished[0]).__name__,
                    )
    finally:
        set_rebuild_starter(None)
        set_round_registry_starter(None)
        await stop_beside()
        await dispose_engine()
        logger.info("score worker stopped")


def _stop_on(cause: WorkerFailFast) -> None:
    fail_fast_causes.append(cause)
    fail_fast.set()


def database_settings(settings: WorkerSettings, api: ApiSettings) -> ApiSettings:
    """A running VM's poll holds its job connection while the handle store takes a
    second, so the pool may overflow to two per VM; idle, it shrinks back."""
    overflow = max(api.database_max_overflow, 2 * settings.max_concurrent_vms)
    return api.model_copy(update={"database_max_overflow": overflow})


def host_queue_for(
    settings: WorkerSettings, temporal: TemporalSettings, work_dir: Path
) -> str | None:
    """This host's queue, or None when the process serves no host scope; only a
    host-scope worker keeps the queue's marker file under `work_dir`."""
    if "host" not in settings.serves:
        return None
    return host_task_queue(temporal, work_dir)


async def drain(workers: Sequence[Worker]) -> None:
    """Shut every Worker down at once, so their drains overlap inside the container's
    one stop grace; the exit stack's later shutdown of each is then a no-op."""
    await asyncio.gather(*(worker.shutdown() for worker in workers))


async def wind_down(
    consumers: Iterable[asyncio.Task[Any]], workers: Sequence[Worker]
) -> list[Any]:
    """Wait out the preparation consumers while every Worker drains, so a preparation
    still running at stop cannot spend the stop grace before the drain begins."""
    outcomes, _ = await asyncio.gather(
        asyncio.gather(*consumers, return_exceptions=True), drain(workers)
    )
    return outcomes


def _start_cleanup_targets(queues: Container[str]) -> tuple[CleanupVersion, ...]:
    """The whole vault, on a control worker outside a local environment, whose database
    may not name what a shared vault holds."""
    # Review (a rolled-back write's secret waits for this) does not hold: nothing reads
    # it, as after a crash, and a release starts a worker.
    if "control" in queues and not get_settings().is_local_environment:
        return (VAULT,)
    return ()


def served_queues(
    settings: WorkerSettings, temporal: TemporalSettings, work_dir: Path
) -> dict[str, str]:
    """The Temporal task queue for each scope in `settings.serves`."""
    names = {
        "shared": lambda: temporal.run_task_queue,
        "host": lambda: host_task_queue(temporal, work_dir),
        "control": lambda: temporal.control_task_queue,
        "imports": lambda: temporal.import_task_queue,
        "scores": lambda: temporal.score_task_queue,
        "finish": lambda: temporal.finish_task_queue,
    }
    return {scope: names[scope]() for scope in settings.serves}


def locked_queues(queues: Mapping[str, str]) -> list[str]:
    """Queues that take a file lock: the host queue, whose trees are on this disk."""
    return [queue for scope, queue in queues.items() if scope == "host"]


#: The one step that only walks a run's tree. `job_cancel` stays on the job queue: it
#: stops a paid VM, which must not wait on this worker. The job queue keeps both.
#: Review note: a set, not one handler: the next heavy step is one name added here.
FINISH_ACTIVITIES = frozenset({"job_terminalize"})


def split_activities(
    handlers: Sequence[Callable[..., Any]],
) -> tuple[list[Callable[..., Any]], list[Callable[..., Any]]]:
    """Job-queue activities (`job_*`) and control-queue activities, in order."""
    job = [
        fn
        for fn in handlers
        if (activity_name(fn) or "").startswith(JOB_ACTIVITY_PREFIX)
    ]
    return job, [fn for fn in handlers if fn not in job]


def _worker(
    client: Client,
    scope: str,
    queue: str,
    activities: JobActivities,
    settings: WorkerSettings,
    imports: Sequence[Callable[..., Any]] = (),
    plugin_runs: Sequence[Callable[..., Any]] = (),
    extra: QueueRegistration = _EMPTY_QUEUE,
) -> Worker:
    """A worker for *scope*'s queue; *imports* are the repository import activities,
    which the imports worker runs on its own slots; *plugin_runs* run on control."""
    job, control = split_activities(activities.all())
    # A stop lets a launch or build in flight finish; a poll loop is cancelled after.
    grace = timedelta(seconds=settings.activity_heartbeat_seconds)
    if scope == "imports":
        return Worker(
            client,
            task_queue=queue,
            workflows=[RepoImportWorkflow, RepoSnapshotWorkflow, *extra.workflows],
            workflow_runner=WORKFLOW_RUNNER,
            activities=[*imports, *extra.activities],
            max_concurrent_activities=settings.max_concurrent_imports,
            graceful_shutdown_timeout=grace,
        )
    if scope == "finish":
        # No workflow: the Python lock these steps hold must stall none.
        # Review note: no cap here. A job end holds one connection, now in this process
        # and not the worker; on 2026-10-31, 83 of 400 were in use and the 7-day peak
        # was 41 ends a minute, so nothing measured needs one.
        return Worker(
            client,
            task_queue=queue,
            activities=[
                *(fn for fn in job if activity_name(fn) in FINISH_ACTIVITIES),
                *extra.activities,
            ],
            max_concurrent_activities=settings.max_concurrent_activities,
            graceful_shutdown_timeout=grace,
        )
    if scope == "control":
        # Imports started here before they had their own queue still finish here.
        return Worker(
            client,
            task_queue=queue,
            workflows=[
                JobDispatcherWorkflow,
                AnalyzeBoardRebuildWorkflow,
                CatalogSearchIndexWorkflow,
                GatewayCleanupWorkflow,
                RoundRegistryWorkflow,
                HousekeepingWorkflow,
                ReconcileWorkflow,
                PreparationAwaiterWorkflow,
                RepoImportWorkflow,
                PluginRunWorkflow,
                TaskQaWorkflow,
                TraceConversionWorkflow,
                *extra.workflows,
            ],
            workflow_runner=WORKFLOW_RUNNER,
            activities=[*control, *imports, *plugin_runs, *extra.activities],
            graceful_shutdown_timeout=grace,
        )
    return Worker(
        client,
        task_queue=queue,
        workflows=[JobWorkflow, *extra.workflows],
        workflow_runner=WORKFLOW_RUNNER,
        activities=[*job, *extra.activities],
        max_concurrent_activities=settings.max_concurrent_activities,
        graceful_shutdown_timeout=grace,
    )


def _score_worker(
    client: Client,
    queue: str,
    settings: WorkerSettings,
    sessions: Any,
    extra: QueueRegistration = _EMPTY_QUEUE,
) -> Worker:
    """The score queue's worker; the one drain workflow runs one pass at a time."""
    return Worker(
        client,
        task_queue=queue,
        workflows=[ScoreDrainWorkflow, *extra.workflows],
        workflow_runner=WORKFLOW_RUNNER,
        activities=[*ScoreDrainActivities(sessions).all(), *extra.activities],
        graceful_shutdown_timeout=timedelta(
            seconds=settings.activity_heartbeat_seconds
        ),
    )


def activity_name(fn: object) -> str | None:
    definition = getattr(fn, "__temporal_activity_definition", None)
    return getattr(definition, "name", None)


async def warm_runner_code(runners: Mapping[str, object]) -> None:
    """Build the wheels and read the runner contract batch VMs need before the first
    claim, so both are what this process started with, not a later pull."""
    if not REMOTE_PHASE_LANES & set(runners):
        return
    try:
        await asyncio.to_thread(process_wheels)
    except CodeBundleUnavailable as exc:
        logger.error("batch phases will fail runner_code_unavailable: %s", exc)
    try:
        await asyncio.to_thread(worker_runner_contract_digest)
    except (OSError, ValueError) as exc:
        logger.error("runner contract unread at startup: %s", exc)


def main(**options: Unpack[WorkerOptions]) -> None:
    """Reload after schema or control-lease faults; leave other fatal errors to the
    operator."""
    # Before settings load, so a crash reading them still logs in the alert format.
    configure_process_logging()
    try:
        asyncio.run(run(**options))
    except (
        DatabaseSchemaMismatch,
        DatabaseSchemaUnreadable,
        WorkerRestartRequired,
        ControlLeaseLost,
        ControlLeaseHeld,
    ) as exc:
        _restart_after_fault(exc)
    except WorkerFailFast as exc:
        logger.critical("worker refused to poll: %s", exc)
        raise SystemExit(1) from None
    except Exception as exc:
        logger.critical("worker crashed: %s", exc, exc_info=True)
        raise


def _backoff_delay(attempt: int) -> int:
    """Seconds before retry *attempt* (from 0): 5, 10, 20, then 30 for every later."""
    return min(30, 5 * 2 ** min(attempt, 3))


def _restart_after_fault(exc: WorkerFailFast) -> None:
    """Carry bounded backoff across exec so a checkout update reloads every retry."""
    try:
        attempt = max(0, int(os.environ.get("GE_WORKER_RESTART_ATTEMPT", "0")))
    except ValueError:
        attempt = 0
    delay = _backoff_delay(attempt)
    logger.error("worker refused to poll: %s; restarting in %ss", exc, delay)
    previous = signal.signal(signal.SIGTERM, _interrupt_restart)
    try:
        time.sleep(delay)
    except KeyboardInterrupt:
        return
    finally:
        signal.signal(signal.SIGTERM, previous)
    os.environ["GE_WORKER_RESTART_ATTEMPT"] = str(min(attempt + 1, 3))
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


def _interrupt_restart(_signal: int, _frame: FrameType | None) -> None:
    """Honor SIGTERM during backoff even when the worker is container PID 1."""
    raise KeyboardInterrupt


if __name__ == "__main__":
    main()
