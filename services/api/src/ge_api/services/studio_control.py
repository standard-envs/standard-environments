"""Load/unload control for Unsloth Studio endpoints, one process-local job
per endpoint (studio load/unload, layer 1 of 3)."""

from __future__ import annotations

import asyncio
import logging
import secrets as _secrets
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_api.schemas import StudioLoadOptionsRead, StudioLoadRequest
from ge_api.services.endpoints import (
    EditSuperseded,
    EndpointNotFound,
    EndpointRefused,
    Resolver,
    _lock,
    _probe_target,
    base_url_for,
    edit_still_current,
    probe_target_for_url,
    refresh_endpoint,
    routing_snapshot,
)
from ge_api.services.live_changes import LIVE_CHANNEL
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.self_hosted_probe import (
    EndpointTransport,
    HttpxEndpointTransport,
    ProbeTarget,
)
from ge_core.adapters.studio_control import (
    STUDIO_LOAD_TIMEOUT_SECONDS,
    StudioControlError,
    StudioLoadOptions,
    StudioLoadProgress,
    StudioStatus,
    load_model,
    unload_model,
)
from ge_core.adapters.studio_control import (
    load_progress as fetch_load_progress,
)
from ge_core.adapters.studio_control import (
    status as fetch_status,
)
from ge_core.config import Settings
from ge_core.models.self_hosted import ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.scrubber import has_credential_shape, scrub

logger = logging.getLogger(__name__)

__all__ = [
    "StudioLoadJob",
    "StudioProgressView",
    "begin_load",
    "evict_job",
    "load_options_for",
    "progress",
    "unload",
]

_State = Literal["loading", "loaded", "failed", "idle"]
#: Studio's error.message is attacker-sized; bound what a job retains.
_MAX_ERROR_LENGTH = 2000
_TRUNCATION_SUFFIX = "...[truncated]"
#: Characters scanned per error, across every secret: 32 passes over a body at
#: the control client's 2 MiB limit.
_SCRUB_BUDGET = 32 * 2 * 1024 * 1024
_UNSCRUBBABLE = "the server's error was too long to show with this many arguments"
#: Terminal jobs beyond this many are evicted, oldest first.
_MAX_JOBS = 256
_SETTINGS_WAIT_SECONDS = 900
_STUDIO_IN_USE_JOBS = "studio-in-use:jobs"
_SETTINGS_LEASE_SECONDS = _SETTINGS_WAIT_SECONDS + STUDIO_LOAD_TIMEOUT_SECONDS + 120
#: How long an adopted load is followed: the lease a load started here gets.
_ADOPTED_LEASE = timedelta(seconds=_SETTINGS_LEASE_SECONDS)
#: Studio has no progress push, so one follower per process reads every running load
#: at the cadence the load form read it before (studio-load-form.tsx, 2 s).
_FOLLOW_SECONDS = 2


@dataclass
class StudioLoadJob:
    """A load this process follows, started here or adopted from Studio; its progress
    is stored for the page."""

    load_request_id: str
    gateway_alias: str
    started_at: datetime
    state: Literal["loading", "loaded", "failed"] = "loading"
    error: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    phase: str | None = None
    model_id: str | None = None
    lease_until: datetime | None = None
    #: Where the follower reads Studio's progress, once the load resolved it.
    follow: tuple[EndpointTransport, ProbeTarget] | None = field(
        default=None, repr=False
    )
    stored: StudioLoadProgress | None = field(default=None, repr=False)
    #: Set when the load's final clear failed; the follower writes it again each tick.
    clear_pending: bool = False


#: Each process's one follower, by the identity of the job registry it follows.
_followers: dict[int, asyncio.Task[None]] = {}


def _stored_progress(
    job: StudioLoadJob, live: StudioLoadProgress | None
) -> StudioLoadProgress:
    """The progress row a page reads: the job's own phase first, then Studio's."""
    # Review note: `phase` is not capped. Studio sends a short phase name (recorded
    # probe, 2026-10-04), the response cap already bounds each read, a row is written
    # only when progress changes, and no write volume has been measured that needs one.
    base = live or StudioLoadProgress(None, bytes_loaded=0, bytes_total=0, fraction=0.0)
    return replace(base, phase=job.phase or base.phase)


#: The `model_endpoints` column that stores each Studio progress field.
_PROGRESS_COLUMNS = {
    item.name: f"studio_load_{item.name}" for item in fields(StudioLoadProgress)
}


def _progress_columns(stored: StudioLoadProgress | None) -> dict[str, object]:
    """Column values for a stored progress row; all null when no load runs."""
    return {
        column: None if stored is None else getattr(stored, name)
        for name, column in _PROGRESS_COLUMNS.items()
    }


def _row_progress(endpoint: ModelEndpoint) -> StudioLoadProgress | None:
    """The follower's last stored progress for `endpoint`, or None when none is."""
    values = {
        name: getattr(endpoint, column) for name, column in _PROGRESS_COLUMNS.items()
    }
    return None if values["bytes_loaded"] is None else StudioLoadProgress(**values)


def _ensure_follower(
    jobs: dict[UUID, StudioLoadJob],
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Start this registry's follower unless one is already following it."""
    running = _followers.get(id(jobs))
    if running is None or running.done():
        _followers[id(jobs)] = asyncio.create_task(_follow_loads(jobs, sessionmaker))


async def _store_progress(
    sessionmaker: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    job: StudioLoadJob,
    stored: StudioLoadProgress | None,
) -> bool:
    """Write `stored` to the endpoint row while `job`'s lease still holds it, and say
    whether it did: a lease another process moved or cleared leaves the row as it is."""
    async with sessionmaker() as session:
        result = await session.execute(
            sa.update(ModelEndpoint)
            .where(
                ModelEndpoint.endpoint_id == endpoint_id,
                ModelEndpoint.studio_load_expires_at == job.lease_until,
            )
            .values(**_progress_columns(stored))
        )
        await session.commit()
    job.stored = stored
    return bool(cast(CursorResult[Any], result).rowcount)


def _still_loading(job: StudioLoadJob) -> bool:
    """Whether a load is in flight: an adopted one has no task, and a task can end with
    its job still loading (endpoint deleted, or cancelled), which nothing follows."""
    return job.task is None or not job.task.done()


async def _clear_lease(
    sessionmaker: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    lease_until: datetime | None,
) -> None:
    """Release a load's lease and its stored progress, unless another load took it."""
    async with sessionmaker() as session:
        await session.execute(
            sa.update(ModelEndpoint)
            .where(
                ModelEndpoint.endpoint_id == endpoint_id,
                ModelEndpoint.studio_load_expires_at == lease_until,
            )
            .values(studio_load_expires_at=None, **_progress_columns(None))
        )
        await session.commit()


async def _wake_endpoint_pages(
    sessionmaker: async_sessionmaker[AsyncSession], endpoint_id: UUID
) -> None:
    """Send the endpoint owner's `endpoints:` subject, as the row's trigger would."""
    async with sessionmaker() as session:
        await session.execute(
            sa.select(
                sa.func.pg_notify(
                    LIVE_CHANNEL, sa.func.concat("endpoints:", ModelEndpoint.user_id)
                )
            ).where(ModelEndpoint.endpoint_id == endpoint_id)
        )
        await session.commit()


async def _follow_one(
    endpoint_id: UUID,
    job: StudioLoadJob,
    jobs: dict[UUID, StudioLoadJob],
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Read one load's progress from Studio and store it if it changed, or write a
    finished load's failed clear again."""
    if job.clear_pending:
        try:
            await _clear_lease(sessionmaker, endpoint_id, job.lease_until)
        except Exception:
            logger.warning("clearing the load lease failed again for %s", endpoint_id)
            return
        job.clear_pending = False
        return
    # An adopted load ends when Studio goes idle or a started load's lease, counted from
    # adoption, runs out; checked before the read, so a dead Studio cannot extend it.
    # Review note: not the stored lease. Ending at a lapsed one while Studio still loads
    # re-adopts it on the next read every tick; refusing adoption freezes the page.
    expired = job.task is None and datetime.now(UTC) - job.started_at > _ADOPTED_LEASE
    live = None
    if job.follow is not None and not expired:
        try:
            live = await fetch_load_progress(*job.follow)
        except Exception:
            # A failed read is not an empty snapshot; keep what is stored.
            logger.debug("load progress unavailable for %s", endpoint_id)
            return
    ended = expired or (job.task is None and live is not None and live.phase is None)
    stored = None if ended else _stored_progress(job, live)
    if stored == job.stored or job.state != "loading":
        return
    try:
        wrote = await _store_progress(sessionmaker, endpoint_id, job, stored)
    except Exception:
        # `stored` stays unchanged, so the next tick writes it again.
        logger.warning("storing load progress failed for %s", endpoint_id)
        return
    if ended:
        # Review (#1443): the lease stays (PR 766). An adopted load's task may still
        # run in another process, and freeing its lease would let a second load start
        # before that task's flag clear lands (PR 479); its expiry bounds the wait.
        jobs.pop(endpoint_id, None)
        if wrote:
            return
        # The load ended in another process, which cleared the row; this process's last
        # reply may have said it was loading, so wake the page to read again.
        try:
            await _wake_endpoint_pages(sessionmaker, endpoint_id)
        except Exception:
            logger.warning("waking pages for %s failed", endpoint_id)


async def _follow_loads(
    jobs: dict[UUID, StudioLoadJob],
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Store every running load's progress when it changes; exit once none runs."""
    try:
        while True:
            await asyncio.sleep(_FOLLOW_SECONDS)
            loading = [
                (key, job)
                for key, job in jobs.items()
                if job.clear_pending or (job.state == "loading" and _still_loading(job))
            ]
            if not loading:
                return
            # One batched tick follows every load at once, so a slow Studio holds back
            # no other load's write and a tick costs at most the slowest read.
            await asyncio.gather(
                *(_follow_one(key, job, jobs, sessionmaker) for key, job in loading)
            )
    finally:
        if _followers.get(id(jobs)) is asyncio.current_task():
            del _followers[id(jobs)]


@dataclass(frozen=True)
class StudioProgressView:
    #: The job's state when it matches this alias, else derived live.
    state: _State
    job: StudioLoadJob | None
    progress: StudioLoadProgress | None


def _model_row(endpoint: ModelEndpoint, gateway_alias: str) -> EndpointModel:
    row = next(
        (
            model
            for model in endpoint.models
            if model.gateway_alias == gateway_alias and model.disappeared_at is None
        ),
        None,
    )
    if row is None:
        raise EndpointNotFound(gateway_alias)
    return row


def _guard_studio(endpoint: ModelEndpoint) -> None:
    if endpoint.revoked_at is not None:
        raise EndpointRefused("a revoked endpoint cannot be controlled")
    if endpoint.server_kind is not ServerKind.UNSLOTH_STUDIO:
        raise EndpointRefused(
            "only an Unsloth Studio endpoint supports load and unload"
        )


async def _target(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    endpoint: ModelEndpoint,
):
    target = await _probe_target(endpoint, store, settings, resolver or Resolver())
    if isinstance(target, CatalogUnavailableReason):
        raise EndpointRefused(f"the endpoint is unreachable ({target.value})")
    return target


def _load_transport(transport: EndpointTransport | None) -> EndpointTransport:
    """`/v1/load` and `/v1/unload` can block for minutes; give them a long
    timeout instead of the probe's 10s default for cheap status calls."""
    return transport or HttpxEndpointTransport(timeout=STUDIO_LOAD_TIMEOUT_SECONDS)


def _sent_secrets(api_key: str | None, options: StudioLoadOptions) -> tuple[str, ...]:
    """What a load sent that its error must not repeat: the endpoint's key and every
    argument token, as the worker keeps the error on the run."""
    # Nothing reads which token is a flag: a key can be shaped like one and sit
    # anywhere, so every token and every part after `=` is a candidate.
    values = [
        part
        for value in options.settings.values()
        if not isinstance(value, str)
        for token in value
        for part in (token, token.partition("=")[2])
    ]
    # Only what the scrubber can replace safely, once each, so the budget below
    # counts real passes.
    # Review (a key under 8 characters or 5 distinct ones stays): that floor is the
    # scrubber's for every secret, since replacing `abc` or `1` would also cut up the
    # server's own words. Withholding an error over any short token would withhold
    # nearly all of them, as `--port` and `9` are short too.
    maskable = sorted({value for value in values if has_credential_shape(value)})
    return tuple(secret for secret in (api_key, *maskable) if secret)


def _truncate_error(message: str, secrets: tuple[str, ...] = ()) -> str:
    """Scrub, then bound, a Studio-supplied error before it is retained: the
    endpoint controls the text and may echo the key it was sent (423 security)."""
    # Each secret is another pass over text the endpoint sizes; past the budget the
    # text is withheld whole, since a cut before scrubbing can show part of a key.
    # Review (the scrubber tries each secret in about 30 encoded forms, which this
    # product does not count): measured, 3,000 short tokens over a 20 KB error take
    # 0.8 s and the 32 secrets over 2 MiB this was sized for take 0.5 s, so the
    # budget holds the stall to the same order either way.
    if len(message) * len(secrets) > _SCRUB_BUDGET:
        return _UNSCRUBBABLE
    message = scrub(message, secrets)
    if len(message) <= _MAX_ERROR_LENGTH:
        return message
    return message[: _MAX_ERROR_LENGTH - len(_TRUNCATION_SUFFIX)] + _TRUNCATION_SUFFIX


def evict_job(jobs: dict[UUID, StudioLoadJob], endpoint_id: UUID) -> None:
    """Drop a job on revoke and cancel a still-running load; the caller
    does not await the cancellation, the event loop finishes it."""
    job = jobs.pop(endpoint_id, None)
    if job is not None and job.task is not None and not job.task.done():
        job.task.cancel()


def _enforce_registry_cap(jobs: dict[UUID, StudioLoadJob]) -> None:
    """Evict the oldest terminal jobs once the registry exceeds its cap; a
    job still loading is never evicted."""
    overflow = len(jobs) - _MAX_JOBS
    if overflow <= 0:
        return
    terminal = sorted(
        (item for item in jobs.items() if item[1].state != "loading"),
        key=lambda item: item[1].started_at,
    )
    for endpoint_id, _job in terminal[:overflow]:
        jobs.pop(endpoint_id, None)


def load_options_for(
    endpoint: ModelEndpoint, model: EndpointModel
) -> StudioLoadOptionsRead | None:
    """The Studio launcher's prefill; null for every other server kind."""
    if endpoint.server_kind is not ServerKind.UNSLOTH_STUDIO:
        return None
    return StudioLoadOptionsRead(
        requested=StudioLoadRequest.model_validate(model.requested_load_options)
        if model.requested_load_options
        else None,
        native_context_length=model.training_context_length,
        context_length=model.context_length,
        parallel_slots=model.parallel_slots,
        gguf_variant=model.effective_quantization,
        speculative_decoding=model.speculative_decoding,
        server_build=model.server_build,
        settings={
            name: value if isinstance(value, str) else list(value)
            for name, value in model.load_settings.items()
        },
    )


def saved_load_options(raw: dict) -> StudioLoadOptions:
    """Validate stored request data and restore the adapter's immutable arguments."""
    request = StudioLoadRequest.model_validate(raw)
    return StudioLoadOptions(
        context_length=request.context_length,
        lanes=request.lanes,
        gguf_variant=request.gguf_variant,
        settings=request.settings(),
    )


async def _clear_loaded_flags(
    sessionmaker: async_sessionmaker[AsyncSession], endpoint_id: UUID
) -> None:
    """Studio switched models but the refresh was lost: no alias may read as
    loaded until a real probe says so (430)."""
    try:
        async with sessionmaker() as session:
            await session.execute(
                sa.update(EndpointModel)
                .where(EndpointModel.endpoint_id == endpoint_id)
                .values(loaded=False)
            )
            await session.commit()
    except Exception:  # noqa: BLE001 -- best effort; the probe still corrects it
        logger.exception("could not clear loaded flags for endpoint %s", endpoint_id)


def verify_loaded_settings(
    model_id: str, options: StudioLoadOptions, live: StudioStatus
) -> None:
    """Refuse a load whose observed model, context, lanes or build differs."""
    # Review (Codex, PR 766, compare the optional settings Studio reports): left out
    # by the principal's call. KV cache and speculative modes are picked from fixed
    # choices, and the run records the values Studio reports, so a round is never
    # mislabelled by them; refusing the load for them adds a gate for an edge case.
    expected = {
        "model": (model_id, live.active_model),
        "context length": (options.context_length, live.context_length),
        "lanes": (options.lanes, live.parallel_slots),
    }
    if options.gguf_variant is not None:
        expected["GGUF variant"] = (options.gguf_variant, live.gguf_variant)
    for label, (requested, actual) in expected.items():
        if requested != actual:
            raise StudioControlError(
                409,
                f"Studio {label}: requested {requested}, "
                f"actual {actual if actual is not None else 'unknown'}. "
                "Settings were not applied.",
            )


async def _endpoint_in_use(session: AsyncSession, endpoint_id: UUID) -> bool:
    """Whether running trials still use this endpoint as model or judge."""
    busy = await session.scalar(
        sa.select(
            sa.exists().where(
                JobSubmission.status == RunStatus.RUNNING,
                JobSubmission.terminal_status.is_(None),
                JobGatewayRoute.job_id == JobSubmission.job_id,
                EndpointModel.endpoint_id == endpoint_id,
                sa.or_(
                    EndpointModel.gateway_alias == JobGatewayRoute.entry_model,
                    EndpointModel.gateway_alias == JobGatewayRoute.judge_model,
                    EndpointModel.legacy_gateway_alias == JobGatewayRoute.entry_model,
                    EndpointModel.legacy_gateway_alias == JobGatewayRoute.judge_model,
                ),
            )
        )
    )
    return bool(busy)


def _settings_wait_error() -> StudioControlError:
    """Return the retryable error for an endpoint still in use at its deadline."""
    return StudioControlError(
        409,
        "Settings were saved but the server is still serving running trials. "
        "Try again when they finish.",
    )


async def _wait_for_endpoint(
    sessionmaker: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    job: StudioLoadJob,
) -> None:
    """Wait for running trials before changing the model they are using."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SETTINGS_WAIT_SECONDS
    with worker_wakes.subscription(
        [_STUDIO_IN_USE_JOBS, f"studio-in-use:{endpoint_id}"]
    ) as changed:
        while True:
            changed.clear()
            async with sessionmaker() as session:
                busy = await _endpoint_in_use(session, endpoint_id)
            if not busy:
                job.phase = None
                return
            worker_wakes.require_available()
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise _settings_wait_error()
            job.phase = "waiting for running trials before applying settings"
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except TimeoutError as exc:
                raise _settings_wait_error() from exc


async def begin_load(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
    gateway_alias: str,
    options: StudioLoadOptions,
    *,
    jobs: dict[UUID, StudioLoadJob],
    sessionmaker: async_sessionmaker[AsyncSession],
    remember: bool = True,
) -> StudioLoadJob:
    """Guard, then fire the load in a background task the process tracks."""
    # Share the worker admission key, but never wait on endpoint/network work
    # while holding it: a per-endpoint key would reopen the count-and-claim race.
    await session.execute(
        sa.text(
            "SELECT pg_advisory_xact_lock(hashtext(current_database()), :lock_key)"
        ),
        {"lock_key": 0x474521},
    )
    await _lock(session, endpoint, wait=False)
    _guard_studio(endpoint)
    model = _model_row(endpoint, gateway_alias)
    existing = jobs.get(endpoint.endpoint_id)
    # A failed task still owns the endpoint until its flag clear lands, or a
    # retry's fresh `loaded=True` could be wiped by the late clear (PR 479).
    if existing is not None and (
        existing.state == "loading"
        or (existing.task is not None and not existing.task.done())
    ):
        raise EndpointRefused("a load is already in progress for this endpoint")
    lease = await session.scalar(
        sa.select(ModelEndpoint.studio_load_expires_at).where(
            ModelEndpoint.endpoint_id == endpoint.endpoint_id
        )
    )
    if lease is not None and lease > datetime.now(UTC):
        raise EndpointRefused("a load is already in progress for this endpoint")
    endpoint_in_use = await _endpoint_in_use(session, endpoint.endpoint_id)
    options.to_request(model.model_id, "validate")
    # Keep explicit intent on failure: reverting to observed defaults would silently
    # shrink the next load again. Only a user request establishes this preference.
    if remember:
        model.requested_load_options = StudioLoadRequest.model_validate(
            {
                "context_length": options.context_length,
                "lanes": options.lanes,
                "gguf_variant": options.gguf_variant,
                **options.settings,
            }
        ).model_dump()
    # Review (Codex, PR 766): a restart mid-wait loses this process's task and the
    # lease stands until it expires; no job state is persisted to resume it, as
    # the lease's own expiry already bounds the wait. Load again after it lapses.
    lease_until = datetime.now(UTC) + timedelta(seconds=_SETTINGS_LEASE_SECONDS)
    endpoint.studio_load_expires_at = lease_until
    await session.flush()
    routing = routing_snapshot(endpoint)
    resolved_transport = _load_transport(transport)
    load_request_id = f"req-{_secrets.token_hex(8)}"
    job = StudioLoadJob(
        load_request_id=load_request_id,
        gateway_alias=gateway_alias,
        started_at=datetime.now(UTC),
        model_id=model.model_id,
        lease_until=lease_until,
    )
    jobs[endpoint.endpoint_id] = job
    _enforce_registry_cap(jobs)
    endpoint_id = endpoint.endpoint_id
    model_id = model.model_id
    base_url = base_url_for(endpoint, settings)
    access = endpoint.access
    secret_ref = endpoint.upstream_key_secret_ref

    async def run() -> None:
        """Resolve the captured destination, then load and verify outside admission."""
        load_sent = False
        sent_secrets = _sent_secrets(None, options)
        try:
            try:
                options.to_request(model_id, load_request_id)
                # Review (Codex, PR 766): without a wait, the route is the one this
                # request just read under the lock; an edit landing in the moments
                # before dispatch is caught by the post-load routing check below.
                if endpoint_in_use:
                    await _wait_for_endpoint(sessionmaker, endpoint_id, job)
                    async with sessionmaker() as route_session:
                        current = (
                            await route_session.execute(
                                sa.select(
                                    ModelEndpoint.public_url,
                                    ModelEndpoint.upstream_key_secret_ref,
                                    ModelEndpoint.revoked_at,
                                ).where(ModelEndpoint.endpoint_id == endpoint_id)
                            )
                        ).one_or_none()
                    if (
                        current is None
                        or tuple(current[:2]) != routing
                        or current[2] is not None
                    ):
                        raise EndpointRefused("endpoint routing changed before load")
                target = await probe_target_for_url(
                    base_url, access, secret_ref, store, resolver or Resolver()
                )
                if isinstance(target, CatalogUnavailableReason):
                    raise EndpointRefused(
                        f"the endpoint is unreachable ({target.value})"
                    )
                sent_secrets = _sent_secrets(target.api_key, options)
                job.follow = (transport or HttpxEndpointTransport(), target)
                # A transport failure may follow a swap Studio already made.
                load_sent = True
                await load_model(
                    resolved_transport, target, options, model_id, load_request_id
                )
            except StudioControlError as exc:
                job.state = "failed"
                job.error = _truncate_error(exc.message, sent_secrets)
                return
            except Exception as exc:
                # A connect/read/TLS failure must not strand the job in
                # "loading" forever -- the next load would 409 until restart.
                job.state = "failed"
                job.error = _truncate_error(str(exc), sent_secrets)
                logger.exception(
                    "load failed for endpoint %s alias %s", endpoint_id, gateway_alias
                )
                return
            # job.state flips to "loaded" only once the refresh below commits, so
            # a progress poll never sees "loaded" while the endpoint row is stale
            # (Codex finding, PR 409; root cause here).
            async with sessionmaker() as fresh_session:
                try:
                    fresh_endpoint = await fresh_session.scalar(
                        sa.select(ModelEndpoint)
                        .options(
                            selectinload(ModelEndpoint.slot),
                            selectinload(ModelEndpoint.models),
                        )
                        .where(ModelEndpoint.endpoint_id == endpoint_id)
                    )
                    if fresh_endpoint is None:
                        return
                    if not await edit_still_current(
                        fresh_session, fresh_endpoint, routing
                    ):
                        # A newer edit owns the routing now; refreshing would
                        # register this load under a URL/token it never used.
                        job.state = "failed"
                        job.error = "endpoint routing changed during load"
                        return
                    _refreshed, probe = await refresh_endpoint(
                        fresh_session,
                        store,
                        settings,
                        proxy,
                        fresh_endpoint,
                        transport=transport,
                        resolver=resolver,
                        expected_routing=routing,
                    )
                    await fresh_session.commit()
                    if probe.ok:
                        verify_loaded_settings(
                            model_id,
                            options,
                            await fetch_status(resolved_transport, target),
                        )
                        job.state = "loaded"
                    else:
                        # refresh_endpoint returns normally on a failed probe
                        # (disconnects the endpoint, leaves the catalog as-is);
                        # unconditional "loaded" here hid that (finding 8).
                        job.state = "failed"
                        reason = probe.reason.value if probe.reason else "unknown"
                        job.error = _truncate_error(
                            f"model loaded but the post-load probe failed: {reason}",
                            sent_secrets,
                        )
                except StudioControlError as exc:
                    # Studio serving other settings is the load's outcome, already
                    # committed; it is reported as itself, not as a refresh failure.
                    job.state = "failed"
                    job.error = _truncate_error(exc.message, sent_secrets)
                except EditSuperseded:
                    # Closes the race between the check above and this refresh,
                    # under refresh_endpoint's own lock; same outcome as above.
                    job.state = "failed"
                    job.error = "endpoint routing changed during load"
                except EndpointRefused:
                    # refresh_endpoint flushes registered rows before raising on
                    # a partial gateway refusal; commit them the same way the
                    # manual refresh route's `_persist_partial` does.
                    try:
                        await fresh_session.commit()
                        verify_loaded_settings(
                            model_id,
                            options,
                            await fetch_status(resolved_transport, target),
                        )
                        job.state = "loaded"
                    except StudioControlError as exc:
                        job.state = "failed"
                        job.error = _truncate_error(exc.message, sent_secrets)
                    except Exception as exc:
                        # A commit failure here is unhandled by the generic
                        # except below (raised inside this except clause), so
                        # without this the job strands "loading" (finding 7).
                        # Roll back so the connection is usable again -- the
                        # `async with` block never sees this caught exception.
                        await fresh_session.rollback()
                        job.state = "failed"
                        job.error = _truncate_error(
                            "model loaded but the partial refresh commit "
                            f"failed: {exc}",
                            sent_secrets,
                        )
                        logger.exception(
                            "partial refresh commit failed for endpoint %s", endpoint_id
                        )
                except Exception as exc:
                    # Unhandled here means uncommitted: without this the job
                    # would strand in "loading" forever, the same failure mode
                    # the load_model except blocks above guard against. Roll
                    # back so a partial flush before the crash cannot leave the
                    # connection aborted for whatever reuses it next.
                    await fresh_session.rollback()
                    job.state = "failed"
                    job.error = _truncate_error(
                        f"model loaded but the endpoint refresh failed: {exc}",
                        sent_secrets,
                    )
                    logger.exception(
                        "post-load refresh failed for endpoint %s", endpoint_id
                    )
        finally:
            # Not just "failed": a cancelled load (backstop or shutdown) leaves
            # the state "loading" with the endpoint's flags just as stale (430).
            if load_sent and job.state != "loaded":
                await _clear_loaded_flags(sessionmaker, endpoint_id)
            try:
                await _clear_lease(sessionmaker, endpoint_id, lease_until)
            except Exception:
                # The page hears the load end only from this write, so retry it.
                logger.warning("clearing the load lease failed for %s", endpoint_id)
                job.clear_pending = True
                _ensure_follower(jobs, sessionmaker)

    job.task = asyncio.create_task(run())
    _ensure_follower(jobs, sessionmaker)
    return job


async def unload(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    proxy: LiteLlmProxyClient | None,
    endpoint: ModelEndpoint,
    gateway_alias: str,
    *,
    jobs: dict[UUID, StudioLoadJob],
) -> ModelEndpoint:
    await _lock(session, endpoint)
    _guard_studio(endpoint)
    model = _model_row(endpoint, gateway_alias)
    target = await _target(session, store, settings, resolver, endpoint)
    await unload_model(_load_transport(transport), target, model.model_id)
    # Studio accepted the unload; forget this alias's job, cancelling a load still
    # waiting to send. Another alias's queued load is not this unload's to cancel.
    tracked = jobs.get(endpoint.endpoint_id)
    if tracked is None or tracked.gateway_alias == gateway_alias:
        evict_job(jobs, endpoint.endpoint_id)
    refreshed, _ = await refresh_endpoint(
        session,
        store,
        settings,
        proxy,
        endpoint,
        transport=transport,
        resolver=resolver,
    )
    return refreshed


async def progress(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    endpoint: ModelEndpoint,
    gateway_alias: str,
    *,
    jobs: dict[UUID, StudioLoadJob],
    sessionmaker: async_sessionmaker[AsyncSession],
) -> StudioProgressView:
    """The process-local job when it matches this alias, else a state
    derived from Studio's own live status and progress."""
    _guard_studio(endpoint)
    tracked = jobs.get(endpoint.endpoint_id)
    job = (
        tracked
        if tracked is not None and tracked.gateway_alias == gateway_alias
        else None
    )
    model = next(
        (
            row
            for row in endpoint.models
            if job is not None
            and job.model_id is not None
            and row.model_id == job.model_id
            and row.disappeared_at is None
        ),
        None,
    ) or _model_row(endpoint, gateway_alias)
    if job is not None and job.state != "loaded":
        # The follower stores a running load's progress; the read serves that row.
        live = _row_progress(endpoint) if job.state == "loading" else None
        return StudioProgressView(state=job.state, job=job, progress=live)
    if tracked is not None and tracked.state == "loading":
        # Another alias is loading; the endpoint-wide live phase is its
        # progress, not this alias's, so nothing here is reportable.
        return StudioProgressView(state="idle", job=None, progress=None)
    target = await _target(session, store, settings, resolver, endpoint)
    default_transport = transport or HttpxEndpointTransport()
    try:
        live = await fetch_load_progress(default_transport, target)
        live_status = await fetch_status(default_transport, target)
    except StudioControlError:
        raise
    except Exception as exc:
        raise StudioControlError(502, f"Studio unreachable: {exc}") from exc
    if live_status.active_model == model.model_id:
        # Only saved intent is verified: stored facts are an observation, and a
        # reload from Studio's own UI does not make a model nobody configured fail.
        options = (
            saved_load_options(model.requested_load_options)
            if model.requested_load_options
            else None
        )
        if options is not None:
            try:
                verify_loaded_settings(
                    model.model_id,
                    options,
                    live_status,
                )
            except StudioControlError as exc:
                failed = StudioLoadJob(
                    "untracked",
                    gateway_alias,
                    datetime.now(UTC),
                    state="failed",
                    error=exc.message,
                )
                return StudioProgressView(state="failed", job=failed, progress=live)
        state: _State = "loaded"
    elif live.phase is not None:
        if job is not None:
            jobs.pop(endpoint.endpoint_id, None)
        state = "loading"
        if endpoint.endpoint_id not in jobs:
            # A load no job follows (its process restarted) is followed from here;
            # storing it now means its end always changes the row the page waits on.
            adopted = StudioLoadJob(
                "adopted",
                gateway_alias,
                datetime.now(UTC),
                lease_until=endpoint.studio_load_expires_at,
                follow=(default_transport, target),
            )
            await _store_progress(
                sessionmaker,
                endpoint.endpoint_id,
                adopted,
                _stored_progress(adopted, live),
            )
            jobs[endpoint.endpoint_id] = adopted
            _ensure_follower(jobs, sessionmaker)
    else:
        if job is not None:
            jobs.pop(endpoint.endpoint_id, None)
        state = "idle"
    return StudioProgressView(
        state=state, job=job if state == "loaded" else None, progress=live
    )
