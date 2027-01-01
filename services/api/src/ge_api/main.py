"""The FastAPI application.

Ports are built once, in the lifespan, and hung on `app.state`. Building them
per request would be slow and -- worse -- would make every request a second
place a backend gets chosen, which is exactly the thing
`ge_core.adapters.factory` exists to prevent.

**Operation ids are explicit and stable.** The frontend generates its client
from this document (the `mise openapi` pattern, ported per SPEC 7), so an
operation id that changes because a function was renamed is a breaking change to
generated code. Deriving them from the route name plus method makes them
predictable rather than accidental.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ge_api.authoring_schemas import AuthoringErrorCode, AuthoringErrorRead
from ge_api.db.background import run_beside, stop_beside
from ge_api.db.session import (
    dispose_engine,
    get_sessionmaker,
)
from ge_api.deps import build_workflow_trace_store
from ge_api.openapi_ids import operation_id
from ge_api.performance import TimedFastAPI, time_loop_steps
from ge_api.routers import (
    activity,
    agents,
    analyses,
    authoring,
    blog_comments,
    blog_drafts,
    blog_reviews,
    bundles,
    campaigns,
    catalog,
    custom_benchmarks,
    dataset_pipelines,
    datasets,
    diagnostics,
    docs,
    draft_deletion,
    forks,
    gateway_calls,
    github_repo_webhook,
    harbor_checks,
    harnesses,
    health,
    human_reviews,
    identity,
    improvement_issues,
    jobs,
    judges,
    leaderboard_model_groups,
    live,
    mcp_catalog,
    observability,
    organizations,
    orgs,
    owned_run_deletion,
    plugin_sign_in,
    plugin_slack,
    plugin_sources,
    prompt_workspaces,
    refinement,
    refinement_edd,
    refinement_eval_planner,
    refinement_sessions,
    repo_sources,
    review,
    review_runners,
    rounds,
    run_group_reruns,
    run_groups,
    run_purge,
    runs,
    search,
    skill_overlays,
    sync_reads,
    task_deletion,
    task_qa,
    tasks,
    team_plans,
    traces,
    trials,
    uploads,
    workflows,
)
from ge_api.routers import (
    cli_proxy as cli_proxy_router,
)
from ge_api.routers import (
    endpoints as endpoints_router,
)
from ge_api.routers import (
    internal_gateway as internal_gateway_router,
)
from ge_api.routers import (
    internal_refinement as internal_refinement_router,
)
from ge_api.routers import (
    relay_plugin as relay_plugin_router,
)
from ge_api.routers import (
    settings as settings_router,
)
from ge_api.routers import (
    studio_control as studio_control_router,
)
from ge_api.services import dataset_upload_alerts
from ge_api.services.analyze_rebuild import ask_owed_beside, set_rebuild_starter
from ge_api.services.api_keys import ApiKeyRepository
from ge_api.services.authoring import (
    AuthoringActionRefused,
    AuthoringConflict,
    AuthoringError,
    AuthoringNotFound,
    AuthoringStorageUnavailable,
    AuthoringValidationError,
)
from ge_api.services.capabilities import (
    cancel_live_report,
    log_capabilities,
    schedule_live_report,
    static_capabilities,
)
from ge_api.services.catalog_search import (
    CHANGED_CHANNEL as CATALOG_SEARCH_CHANGED_CHANNEL,
)
from ge_api.services.catalog_search import (
    READY_CHANNEL as CATALOG_SEARCH_READY_CHANNEL,
)
from ge_api.services.catalog_search import (
    CatalogSearchHolder,
    set_catalog_search,
)
from ge_api.services.catalog_search_build import build_owed
from ge_api.services.cli_evidence_storage import build_private_evidence_storage
from ge_api.services.compute_accounting import (
    ComputeAccounting,
    compute_accounting_scope,
)
from ge_api.services.credential_vault_options import (
    persist_deployment_credential_options,
)
from ge_api.services.fork_admission import ForkAdmission, fork_admission_scope
from ge_api.services.gateway_cleanup import (
    ask_cleanup_beside,
    set_gateway_cleanup_starter,
)
from ge_api.services.harness_releases import (
    HarnessCatalogUnavailable,
    cancel_inflight_harness_syncs,
)
from ge_api.services.launch_admission import LaunchAdmission, admission_scope
from ge_api.services.live_changes import (
    LIVE_CHANNEL,
    SEARCH_V2_SUBJECT,
    live_wakes,
    receive_live_change,
)
from ge_api.services.platform_catalogs import stored_platform_catalogs
from ge_api.services.plugin_cards import publish_plugin_cards
from ge_api.services.plugin_sources import publish_plugin_sources
from ge_api.services.refinement_service import RefinementService
from ge_api.services.round_registry_ask import (
    ask_marked_beside,
    set_round_registry_starter,
)
from ge_api.services.run_outputs import LaneOutputUnavailable
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.services.score_drain import ask_waiting_beside, set_score_drain_starter
from ge_api.services.search_v2_reader import SearchV2Holder
from ge_api.services.search_v2_revisions import (
    ACCESS_CHANGED_CHANNEL,
    CONTENT_CHANGED_CHANNEL,
)
from ge_api.services.search_v2_sync import READY_CHANNEL as SEARCH_V2_READY_CHANNEL
from ge_api.services.search_v2_sync import SearchV2Coordinator
from ge_api.services.site_counts import (
    SITE_COUNTS_CHANNEL,
    SiteCountsPublisher,
    landing_kv,
)
from ge_api.services.task_qa_commands import COMMAND_CHANNEL, command_wakes
from ge_api.services.task_qa_wakes import TASK_QA_EVENT_CHANNEL, task_qa_wakes
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_api.services.temporal_control import (
    TemporalDatasetWorkflowClient,
    configure_runner_publications,
)
from ge_api.services.transfer_accounting import (
    TransferAccounting,
    transfer_accounting_scope,
)
from ge_api.services.worker_wakes import QUEUE_CHANNEL, worker_wakes
from ge_api.settings import (
    PRODUCT_NAME,
    ApiSettings,
    get_api_settings,
    resolved_catalog_keys,
)
from ge_core.adapters.factory import build_object_storage, build_services
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.config import IdentityBackend, Settings, get_settings
from ge_core.ports.identity import IdentityProvider
from ge_core.process_logging import configure_process_logging, start_cpu_line

logger = logging.getLogger(__name__)
# WARNING keeps today's volume (Python's last-resort handler level) and adds the level
# token the production alerts match; uvicorn's own loggers keep their handlers.
configure_process_logging(logging.WARNING)


def _receive_live_change(connection: Any, pid: int, channel: str, payload: str) -> None:
    """Scope readiness notices to this deployment and forward other subjects."""
    receive_live_change(
        connection,
        pid,
        channel,
        payload,
        deployment=get_settings().deployment,
        wakes=live_wakes,
        workers=worker_wakes,
    )


type OidcFactory = Callable[
    [Settings, ApiSettings, async_sessionmaker[AsyncSession]],
    AbstractAsyncContextManager[IdentityProvider],
]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run start-up and shutdown with every task step timed, removing the timer however
    either ends."""
    stop_timing_steps = time_loop_steps(asyncio.get_running_loop())
    try:
        async with AsyncExitStack() as resources:
            resources.push_async_callback(dispose_engine)
            async with _ports_lifespan(app, resources):
                yield
    finally:
        stop_timing_steps()


@asynccontextmanager
async def _ports_lifespan(
    app: FastAPI, resources: AsyncExitStack
) -> AsyncIterator[None]:
    """Build the ports once, log what this deployment cannot do, close them on exit."""
    api_settings: ApiSettings = (
        getattr(app.state, "api_settings", None) or get_api_settings()
    )
    core_settings = get_settings()

    app.state.api_settings = api_settings
    app.state.stream_shutdown = asyncio.Event()
    app.state.refinement_service = RefinementService(api_settings)
    app.state.sessionmaker = get_sessionmaker(api_settings)
    oidc_factory: OidcFactory | None = getattr(app.state, "oidc_factory", None)
    provider = None
    if (
        oidc_factory is not None
        and core_settings.identity.backend is IdentityBackend.OIDC
    ):
        provider = await resources.enter_async_context(
            oidc_factory(core_settings, api_settings, app.state.sessionmaker)
        )
    app.state.services = build_services(
        core_settings,
        oidc_provider=provider,
        api_key_authenticator=ApiKeyRepository(
            app.state.sessionmaker,
            key_prefix=core_settings.identity.api_key_prefix,
        ),
        handle_store=PostgresHandleStore(app.state.sessionmaker),
    )
    artifact_storage = None
    original_artifact_storage = None
    live_tasks = []
    site_counts: SiteCountsPublisher | None = None
    catalog_search: CatalogSearchHolder | None = None
    search_v2: SearchV2Coordinator | None = None
    listener = None
    cpu_line = start_cpu_line()
    try:
        if api_settings.zero_enabled:
            await persist_deployment_credential_options(
                app.state.sessionmaker, app.state.services
            )
            await publish_plugin_cards(app.state.sessionmaker)
            run_beside(
                lambda: publish_plugin_sources(
                    app.state.sessionmaker, app.state.services
                ),
                "plugin sources bootstrap",
            )
        # Cold trace restores must not occupy authoring and execution slots.
        artifact_storage = build_object_storage(core_settings)
        app.state.artifact_storage = artifact_storage
        original_artifact_storage = build_private_evidence_storage(
            core_settings, api_settings, artifact_storage
        )
        app.state.original_artifact_storage = original_artifact_storage
        app.state.workflow_trace_store = build_workflow_trace_store(core_settings)
        configure_runner_publications(app.state.services)
        app.state.model_catalogs = build_model_catalog_service(
            app.state.services.model_gateway,
            secret_store=app.state.services.secrets,
            catalog_refresh_seconds=api_settings.catalog_refresh_seconds,
            catalog_keys=resolved_catalog_keys(api_settings),
            stored=stored_platform_catalogs(app.state.sessionmaker),
        )
        # Catalog writes notify; this recounts once per burst for the landing's KV.
        site_counts = SiteCountsPublisher(
            app.state.sessionmaker, landing_kv(api_settings)
        )
        catalog_search = CatalogSearchHolder(
            app.state.sessionmaker,
            app.state.services.storage,
            core_settings.data_dir / "catalog-search",
            TemporalDatasetWorkflowClient(
                core_settings.job_temporal
            ).start_catalog_search_build,
            lambda: build_owed(app.state.sessionmaker),
        )
        set_catalog_search(catalog_search)
        app.state.search_v2_holder = SearchV2Holder(
            app.state.services.storage, core_settings.data_dir / "search-v2"
        )
        search_v2 = SearchV2Coordinator(
            app.state.sessionmaker,
            app.state.search_v2_holder,
            TemporalDatasetWorkflowClient(
                core_settings.job_temporal
            ).start_search_v2_build,
            lambda: live_wakes.notify(SEARCH_V2_SUBJECT),
            build_enabled=core_settings.search_v2_build_target is not None,
        )

        def resync_upload_alerts() -> None:
            """Restore in-flight stalls after a listener outage."""
            run_beside(
                lambda: dataset_upload_alerts.resync(app.state.sessionmaker),
                "dataset upload alerts",
            )

        listener = TaskShareAuthorizationListener(
            api_settings.required_database_url(),
            cloud_sql_instance=api_settings.cloud_sql_instance,
            cloud_sql_impersonate=api_settings.cloud_sql_impersonate,
            channels={
                TASK_QA_EVENT_CHANNEL: task_qa_wakes.receive,
                COMMAND_CHANNEL: command_wakes.receive,
                SITE_COUNTS_CHANNEL: site_counts.receive,
                dataset_upload_alerts.CHANNEL: dataset_upload_alerts.receive,
                CATALOG_SEARCH_CHANGED_CHANNEL: catalog_search.receive_changed,
                CATALOG_SEARCH_READY_CHANNEL: catalog_search.receive_ready,
                CONTENT_CHANGED_CHANNEL: search_v2.receive_changed,
                ACCESS_CHANGED_CHANNEL: search_v2.receive_access,
                SEARCH_V2_READY_CHANNEL: search_v2.receive_ready,
                LIVE_CHANNEL: _receive_live_change,
                QUEUE_CHANNEL: worker_wakes.receive,
            },
            on_reconnect=(
                live_wakes.resync,
                command_wakes.resync,
                worker_wakes.resync,
                catalog_search.resync,
                search_v2.resync,
                site_counts.resync,
                resync_upload_alerts,
            ),
            on_disconnect=(
                live_wakes.disconnect,
                command_wakes.resync,
                worker_wakes.disconnect,
            ),
        )
        app.state.trial_stream_authorization_listener = listener
        await listener.start()
        if listener.connected:
            search_v2.resync()
            resync_upload_alerts()
            live_wakes.resync()
            worker_wakes.resync()
        else:
            live_wakes.disconnect()
        # A notice sent while LISTEN reconnects is lost (PR 1415); reconnects resync.
        site_counts.start()
        await catalog_search.start()

        set_rebuild_starter(
            TemporalDatasetWorkflowClient(
                core_settings.job_temporal
            ).start_analyze_rebuild
        )
        set_score_drain_starter(
            TemporalDatasetWorkflowClient(core_settings.job_temporal).start_score_drain
        )
        set_gateway_cleanup_starter(
            TemporalDatasetWorkflowClient(
                core_settings.job_temporal
            ).start_gateway_cleanup
        )
        set_round_registry_starter(
            TemporalDatasetWorkflowClient(
                core_settings.job_temporal
            ).start_round_registry
        )
        # Start each owner whose rebuild start a dead process lost.
        ask_owed_beside(app.state.sessionmaker)
        # Start the drain if a dead process lost its start and a change still waits.
        ask_waiting_beside(app.state.sessionmaker)
        # Clean up if a dead process lost its ask after a revoke or a key release.
        ask_cleanup_beside()
        # Register rounds if a dead process lost its ask and a mark still waits.
        ask_marked_beside(app.state.sessionmaker)
        logger.info(
            "started environment=%s storage=%s identity=%s runner=%s",
            core_settings.environment_name,
            core_settings.storage.backend.value,
            core_settings.identity.backend.value,
            core_settings.runner.environment.value,
        )
        log_capabilities(static_capabilities(core_settings, api_settings))
        live_tasks = schedule_live_report(
            app.state.services,
            app.state.model_catalogs,
            app.state.sessionmaker,
        )
        yield
    finally:
        cpu_line.set()
        await studio_control_router.stop_loads(app)
        set_rebuild_starter(None)
        set_score_drain_starter(None)
        set_gateway_cleanup_starter(None)
        set_round_registry_starter(None)
        # The start pass and every background start end before the engine does.
        await stop_beside()
        await cancel_live_report(live_tasks)
        try:
            if listener is not None:
                await listener.close()
        finally:
            if site_counts is not None:
                await site_counts.close()
            if search_v2 is not None:
                await search_v2.close()
            set_catalog_search(None)
            if catalog_search is not None:
                await catalog_search.close()
            try:
                first_error: Exception | None = None
                storages = (
                    artifact_storage,
                    original_artifact_storage,
                    app.state.services.storage,
                    # The KMS vault holds a bucket client and an HTTP session.
                    app.state.services.secrets,
                    getattr(app.state, "workflow_trace_store", None),
                )
                closed: set[int] = set()
                for storage in storages:
                    if storage is None or id(storage) in closed:
                        continue
                    closed.add(id(storage))
                    try:
                        if storage is not None and hasattr(storage, "close"):
                            await storage.close()
                    except Exception as exc:  # noqa: BLE001 -- close the other client
                        first_error = first_error or exc
                if first_error is not None:
                    raise first_error
            finally:
                await cancel_inflight_harness_syncs()


async def _validation_error_without_echo(
    request: Request, exc: Exception
) -> JSONResponse:
    """422 bodies, minus the input that produced them.

    **FastAPI echoes the request body back on a validation failure, and that is
    a credential leak.** Pydantic v2 attaches `input` to every error, and for a
    `missing` error `input` is the *whole parsed body* -- so `POST
    /settings/credentials` without a `label` returns 422 with the secret
    verbatim in the response. The write-only property that
    `UserCredentialRead` and `routers/settings` both promise is true of every
    route we wrote and false on the one path FastAPI writes for us.

    Stripping `input` and `ctx` globally rather than only for the credential
    route: the same hole opens on any future endpoint that accepts a secret,
    and a per-route fix is one somebody forgets. What survives is `type`,
    `loc`, and `msg` -- which is what a client needs to fix its request; the
    value it just sent is not something it needs handed back.
    """
    assert isinstance(exc, RequestValidationError)
    if _is_authoring_path(request.url.path):
        payload = AuthoringErrorRead(
            code="request_validation",
            detail="request validation failed",
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=jsonable_encoder(payload),
        )
    errors = exc.errors()
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "detail": [
                {k: v for k, v in error.items() if k not in ("input", "ctx", "url")}
                for error in jsonable_encoder(errors)
            ]
        },
    )


def _is_authoring_path(path: str) -> bool:
    return (
        path == "/drafts"
        or path.startswith("/drafts/")
        or (path.startswith("/tasks/") and path.endswith("/drafts"))
        or (
            path.startswith("/tasks/")
            and (path.endswith("/fork") or path.endswith("/forks"))
        )
        or (path.startswith("/tasks/") and path.endswith("/workspace"))
        or (
            path.startswith("/review/submissions/")
            and (path.endswith("/tree") or "/files/" in path)
        )
    )


async def _authoring_error_response(request: Request, exc: Exception) -> JSONResponse:
    """Translate service failures without leaking private resource existence."""
    del request
    assert isinstance(exc, AuthoringError)
    current_revision_id = None
    code: AuthoringErrorCode
    if isinstance(exc, AuthoringNotFound):
        status_code = status.HTTP_404_NOT_FOUND
        code = "authoring_not_found"
        detail = "authoring resource not found"
    elif isinstance(exc, AuthoringConflict):
        status_code = status.HTTP_409_CONFLICT
        current_revision_id = exc.current_revision_id
        code = "revision_conflict" if current_revision_id else "authoring_conflict"
        detail = str(exc)
    elif isinstance(exc, AuthoringValidationError):
        status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
        code = "authoring_validation"
        detail = str(exc)
    elif isinstance(exc, AuthoringStorageUnavailable):
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        code = "layered_authoring_unavailable"
        detail = str(exc)
    elif isinstance(exc, AuthoringActionRefused):
        status_code = exc.status_code
        code = exc.code
        detail = str(exc)
    else:  # pragma: no cover - registration below names every concrete error
        raise AssertionError(f"unhandled authoring error: {type(exc).__name__}")
    payload = AuthoringErrorRead(
        code=code,
        detail=detail,
        current_revision_id=current_revision_id,
    )
    return JSONResponse(status_code=status_code, content=jsonable_encoder(payload))


def _apply_private_cache_boundary(request: Request, response: Response) -> Response:
    """Keep every principal-scoped response out of shared caches."""
    path = request.url.path
    existing_private_read = request.method == "GET" and (
        path.startswith("/harnesses")
        or path == "/agents"
        or path.startswith("/search/")
        or path == "/tasks"
        or path.startswith("/tasks/")
        or path.startswith("/jobs/")
        or path == "/run-groups"
        or path.startswith("/run-groups/")
        or path.startswith("/observability/")
        or path == "/skill-overlays"
        or path.startswith("/skill-overlays/")
        # One URL, per-user bodies: runs and trials are visibility-scoped
        # (Devin, PR 102 flagged /runs; widened to /trials — only its stream had it).
        or path == "/runs"
        or path.startswith("/runs/")
        or path == "/trials"
        or path.startswith("/trials/")
        # A completed round's members are filtered by `job_visible_to` (PR 782).
        or path.startswith("/rounds/")
        or path.startswith("/round-analyses/")
        # A run-group or jobs analysis is its runs' submitter's alone (ge-analyze).
        or path.startswith("/task-qa/")
        or path == "/analyses"
        or path.startswith("/analyses/")
        # An issue follows the report that raised it, so each reader sees their own.
        or path == "/improvement-issues"
        # `/datasets/{id}/tasks` is `visible_to`-filtered, so two principals
        # get different bodies from one URL -- exactly R0's shared-cache
        # hazard. The publication routes carry no principal-scoped body, but
        # they are covered by the same prefix rather than carved out: a
        # carve-out is a thing to get wrong the day membership data reaches
        # one of them.
        or path == "/datasets"
        or path.startswith("/datasets/")
        or path == "/judges/models"
    )
    if (
        existing_private_read
        or path.startswith("/harnesses")
        # Signed-in reads, like the harness source pages beside them.
        or path == "/mcp-catalog"
        or path.startswith("/mcp-catalog/")
        or path == "/health/whoami"
        or any(
            path == prefix or path.startswith(f"{prefix}/")
            for prefix in ("/admin", "/settings", "/identity")
        )
        or _is_authoring_path(path)
        or path.startswith("/catalog/")
        # A posted trial set is a read whose body is filtered to the caller.
        or path.startswith("/observability/")
        # Definitions are authenticated and run rows include `requested_by`;
        # mutations return those same principal-bearing rows.
        or path == "/dataset-pipelines"
        or path.startswith("/dataset-pipelines/")
        # Owner-only benchmarks and private forks, reads and writes alike.
        or path == "/custom-benchmarks"
        or path.startswith("/custom-benchmarks/")
        or path == "/forks"
        or path.startswith("/forks/")
        # Connect and add return the caller's GitHub repositories, as reads do.
        or path == "/repo-sources"
        or path.startswith("/repo-sources/")
        # Each caller's orgs, and their own email among the members.
        or path == "/orgs"
        or path.startswith("/orgs/")
        # Members' names and invited people's emails.
        or path == "/organizations"
        or path.startswith("/organizations/")
        # What each caller is charged, in a build that serves these routes.
        or path == "/charges"
        or path.startswith("/charges/")
        or path == "/docs"
        or path.startswith("/docs/")
    ):
        response.headers["Cache-Control"] = "private, no-store"
        vary = {
            item.strip()
            for item in response.headers.get("Vary", "").split(",")
            if item.strip()
        }
        vary.add("X-Dev-User")
        response.headers["Vary"] = ", ".join(sorted(vary, key=str.casefold))
    return response


def _private_cache_boundary(app: ASGIApp) -> ASGIApp:
    """Mark each answer as it starts. FastAPI's `middleware("http")` would end one that
    fails midway as it ends a whole one, so a cut download would look complete."""

    async def bound(scope: Scope, receive: Receive, send: Send) -> None:
        """Pass one request on, and its answer's messages as the app sends them."""
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        request = Request(scope)

        async def marked(message: Message) -> None:
            """Put the private headers on the message that carries headers."""
            if message["type"] == "http.response.start":
                response = Response()
                response.raw_headers = list(message.get("headers", ()))
                _apply_private_cache_boundary(request, response)
                message["headers"] = response.raw_headers
            await send(message)

        await app(scope, receive, marked)

    return bound


async def _harness_catalog_unavailable(request: Request, exc: Exception) -> Response:
    """A failed release feed is retryable and never exposes its upstream error."""
    assert isinstance(exc, HarnessCatalogUnavailable)
    logger.warning("harness release refresh failed: %s", exc)
    harnesses = ", ".join(exc.failed)
    response = JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": f"Release catalog unavailable for {harnesses}; try again."},
    )
    return _apply_private_cache_boundary(request, response)


async def _lane_output_unavailable(request: Request, exc: Exception) -> Response:
    """A run's stored tree could not be read: an outage (503), never a miss (445)."""
    response = JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": str(exc)}
    )
    return _apply_private_cache_boundary(request, response)


async def _task_storage_unreachable(request: Request, exc: Exception) -> Response:
    """Admission could not reach the task store: an outage to retry (503), not a 500."""
    response = JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": str(exc)}
    )
    return _apply_private_cache_boundary(request, response)


async def _unhandled_error_response(request: Request, exc: Exception) -> Response:
    """Preserve the private boundary on Starlette's outer 500 response."""
    del exc
    response = PlainTextResponse(
        "Internal Server Error", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
    )
    return _apply_private_cache_boundary(request, response)


class RedactRelayPluginPath(logging.Filter):
    """frps can only carry its secret in the path; keep it out of access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact(value) for key, value in record.args.items()}
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        return True

    @classmethod
    def install(cls, *names: str) -> None:
        """Attach once per named logger; a repeat call adds nothing."""
        for name in names:
            target = logging.getLogger(name)
            if not any(isinstance(f, cls) for f in target.filters):
                target.addFilter(cls())


def _redact(value: object) -> object:
    if isinstance(value, str) and "/relay/plugin/" in value:
        return _RELAY_PLUGIN_PATH.sub(r"\1[redacted]", value)
    return value


_RELAY_PLUGIN_PATH = re.compile(r"(/relay/plugin/)[^\s/?\"]+")


def _launch_admission(app: ASGIApp, policy: LaunchAdmission | None) -> ASGIApp:
    """ASGI starts the lifespan and each request in separate tasks."""

    async def bound(scope: Scope, receive: Receive, send: Send) -> None:
        """Keep the policy through response background work."""
        with admission_scope(policy):
            await app(scope, receive, send)

    return bound


def _fork_admission(app: ASGIApp, policy: ForkAdmission | None) -> ASGIApp:
    """Keep the fork policy through each request and its background work."""

    async def bound(scope: Scope, receive: Receive, send: Send) -> None:
        """Bind the policy around one ASGI request."""
        with fork_admission_scope(policy):
            await app(scope, receive, send)

    return bound


def _accounting(
    app: ASGIApp, compute: ComputeAccounting | None, transfer: TransferAccounting | None
) -> ASGIApp:
    """ASGI starts the lifespan and each request in separate tasks."""

    async def bound(scope: Scope, receive: Receive, send: Send) -> None:
        """Keep both accounting policies through response background work."""
        with compute_accounting_scope(compute), transfer_accounting_scope(transfer):
            await app(scope, receive, send)

    return bound


def _build_openapi_off_the_loop(app: ASGIApp, *, api: FastAPI) -> ASGIApp:
    """Build the API description in a thread: on the loop it stalled every request."""
    builder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openapi")

    def build() -> None:
        """Run on the one thread: FastAPI stores its document before ours is whole."""
        try:
            api.openapi()
        except BaseException:
            api.openapi_schema = None
            raise

    async def bound(scope: Scope, receive: Receive, send: Send) -> None:
        """Have the document built before FastAPI's own route reads it."""
        if scope.get("path") == api.openapi_url:
            await asyncio.get_running_loop().run_in_executor(builder, build)
        await app(scope, receive, send)

    return bound


def create_app(
    api_settings: ApiSettings | None = None,
    *,
    oidc_factory: OidcFactory | None = None,
    launch_admission: LaunchAdmission | None = None,
    fork_admission: ForkAdmission | None = None,
    compute_accounting: ComputeAccounting | None = None,
    transfer_accounting: TransferAccounting | None = None,
    guide_folders: tuple[Path, ...] = (),
) -> FastAPI:
    """Build the API. Include additional routers before the first OpenAPI read."""
    RedactRelayPluginPath.install("uvicorn.access", "uvicorn.error", "ge_api")
    settings = api_settings or get_api_settings()
    app = TimedFastAPI(
        title=f"{PRODUCT_NAME} API",
        version=settings.version,
        lifespan=lifespan,
        generate_unique_id_function=operation_id,
        description=(
            f"Backend for the {PRODUCT_NAME} platform. Harbor owns "
            "execution and grading; this service owns the index, the review "
            "pipeline, the catalog, and the market."
        ),
    )
    app.state.api_settings = settings
    app.state.oidc_factory = oidc_factory
    app.state.guide_folders = guide_folders
    app.state.stream_shutdown = asyncio.Event()

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(_private_cache_boundary)
    app.add_middleware(_launch_admission, policy=launch_admission)
    app.add_middleware(_fork_admission, policy=fork_admission)
    app.add_middleware(
        _accounting, compute=compute_accounting, transfer=transfer_accounting
    )
    app.add_middleware(_build_openapi_off_the_loop, api=app)

    # Registered before the routers so nothing can 422 with an echoed body.
    app.add_exception_handler(RequestValidationError, _validation_error_without_echo)
    app.add_exception_handler(Exception, _unhandled_error_response)
    app.add_exception_handler(LaneOutputUnavailable, _lane_output_unavailable)
    app.add_exception_handler(HarnessCatalogUnavailable, _harness_catalog_unavailable)
    app.add_exception_handler(TaskStorageUnreachable, _task_storage_unreachable)
    app.add_exception_handler(
        run_groups.HarnessVersionConflict, run_groups.harness_version_conflict_response
    )
    for error_type in (
        AuthoringNotFound,
        AuthoringConflict,
        AuthoringValidationError,
        AuthoringStorageUnavailable,
        AuthoringActionRefused,
    ):
        app.add_exception_handler(error_type, _authoring_error_response)

    app.include_router(docs.router)
    app.include_router(health.router)
    app.include_router(identity.router)
    app.include_router(sync_reads.router)
    app.include_router(live.router)
    app.include_router(blog_drafts.router)
    app.include_router(blog_reviews.router)
    app.include_router(blog_comments.router)
    app.include_router(agents.router)
    app.include_router(harnesses.router)
    # Review asked for a create_app test of this line; the pre-push contracts-openapi
    # check (export_openapi.py --check) already fails when openapi.json's mcp-catalog
    # operations go missing from this app.
    app.include_router(mcp_catalog.router)
    app.include_router(bundles.router)
    app.include_router(uploads.router)
    app.include_router(team_plans.router)
    app.include_router(tasks.router)
    app.include_router(datasets.router)
    app.include_router(search.router)
    app.include_router(custom_benchmarks.router)
    app.include_router(leaderboard_model_groups.router)
    app.include_router(forks.router)
    app.include_router(dataset_pipelines.router)
    app.include_router(authoring.router)
    app.include_router(harbor_checks.router)
    app.include_router(diagnostics.router)
    app.include_router(trials.router)
    app.include_router(traces.router)
    app.include_router(workflows.router)
    app.include_router(refinement.router)
    app.include_router(refinement_eval_planner.router)
    app.include_router(refinement.app_owned_router)
    app.include_router(refinement_sessions.router)
    app.include_router(refinement_edd.router)
    app.include_router(observability.router)
    app.include_router(jobs.router)
    app.include_router(judges.router)
    app.include_router(run_groups.router)
    app.include_router(human_reviews.router)
    app.include_router(human_reviews.runs_router)
    app.include_router(campaigns.router)
    app.include_router(run_group_reruns.router)
    app.include_router(skill_overlays.router)
    app.include_router(orgs.router)
    # Review finding (no in-app guide) does not hold: no page calls these session-only
    # routes yet, so nobody can use them, and the guide ships with the page.
    app.include_router(organizations.router)
    app.include_router(repo_sources.router)
    app.include_router(github_repo_webhook.router)
    app.include_router(prompt_workspaces.router)
    app.include_router(rounds.router)
    app.include_router(task_qa.router)
    app.include_router(analyses.router)
    app.include_router(analyses.legacy_router)
    app.include_router(improvement_issues.router)
    app.include_router(run_purge.router)
    app.include_router(activity.router)
    app.include_router(owned_run_deletion.router)
    app.include_router(task_deletion.router)
    app.include_router(draft_deletion.router)
    app.include_router(runs.router)
    app.include_router(review.router)
    app.include_router(catalog.router)
    app.include_router(settings_router.router)
    app.include_router(gateway_calls.router)
    app.include_router(endpoints_router.router)
    app.include_router(studio_control_router.router)
    app.include_router(relay_plugin_router.router)
    app.include_router(internal_gateway_router.router)
    app.include_router(internal_refinement_router.router)
    app.include_router(cli_proxy_router.router)
    app.include_router(review_runners.router)
    app.include_router(plugin_slack.router)
    app.include_router(plugin_sign_in.router)
    app.include_router(plugin_sources.router)
    _publish_streamed_body_schemas(app)
    return app


def _publish_streamed_body_schemas(app: FastAPI) -> None:
    """Add the request-body schemas of routes that read the raw stream, so the
    contract is unchanged (FastAPI's "Extending OpenAPI" hook)."""
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        """The OpenAPI schema, with the streamed upload's body described."""
        if app.openapi_schema is None:
            schema = generate()
            schema.setdefault("components", {}).setdefault("schemas", {}).update(
                bundles.STREAMED_BODY_SCHEMAS
            )
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


fastapi_app = create_app()
app = fastapi_app
