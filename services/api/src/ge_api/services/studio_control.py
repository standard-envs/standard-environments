"""Durable Studio load identity and outcomes, with process-local task handles."""

from __future__ import annotations

import asyncio
import logging
import secrets as _secrets
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction, selectinload

from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_api.db.tables import (
    StudioLoadJob as StudioLoadJobRow,
)
from ge_api.schemas import StudioLoadOptionsRead, StudioLoadRequest
from ge_api.services.endpoints import (
    EditSuperseded,
    EndpointNotFound,
    EndpointRefused,
    ProbeSuperseded,
    Resolver,
    _invalidate_studio_lane_facts,
    _lock,
    _probe_target,
    probe_now,
    refresh_endpoint,
    routing_snapshot,
)
from ge_api.services.live_changes import LIVE_CHANNEL
from ge_api.services.worker_wakes import worker_wakes
from ge_cli_core.scrubber import has_credential_shape, scrub
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.self_hosted_probe import (
    PROBE_TIMEOUT_SECONDS,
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
from ge_core.models.load_settings import load_request_fields
from ge_core.models.self_hosted import ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore

logger = logging.getLogger(__name__)

#: Every load task this process started and has not seen finish, evicted ones too:
#: they leave their registry, but shutdown must still await them.
_started_loads: set[asyncio.Task[None]] = set()

__all__ = [
    "StudioLoadJob",
    "StudioProgressView",
    "begin_load",
    "cancel_loads",
    "evict_job",
    "load_job_snapshot",
    "load_options_for",
    "read_load_job",
    "progress",
    "unload",
]

_JobState = Literal["loading", "loaded", "failed"]
_State = Literal["loading", "loaded", "failed", "idle"]
#: Studio's error.message is attacker-sized; bound what a job retains.
_MAX_ERROR_LENGTH = 2000
_TRUNCATION_SUFFIX = "...[truncated]"
#: Characters scanned per error, across every secret: 32 passes over a body at
#: the control client's 2 MiB limit.
_SCRUB_BUDGET = 32 * 2 * 1024 * 1024
_UNSCRUBBABLE = "the server's error was too long to show with this many arguments"
_SETTINGS_WAIT_SECONDS = 900
_STUDIO_IN_USE_JOBS = "studio-in-use:jobs"
_SETTINGS_LEASE_SECONDS = _SETTINGS_WAIT_SECONDS + STUDIO_LOAD_TIMEOUT_SECONDS + 120


_COMMIT_ACTIONS_KEY = "ge_studio_load_commit_actions"
_INTERRUPTED = "Studio load interrupted; start a new load to try again"
_WAITING = "waiting for running trials before applying settings"


@dataclass(frozen=True)
class StudioLoadJob:
    """A durable outcome snapshot; `loaded` is historical, not current model state."""

    load_request_id: str
    gateway_alias: str
    started_at: datetime
    state: _JobState = "loading"
    error: str | None = None
    model_id: str | None = None
    interrupted: bool = False
    started_by_worker: bool = False
    failure_consumed_by_job_id: UUID | None = None


def load_job_snapshot(
    row: StudioLoadJobRow | None, lease_until: datetime | None
) -> StudioLoadJob | None:
    """Read the stored outcome, deriving interruption from an expired loading lease."""
    if row is None:
        return None
    interrupted = row.state == "loading" and (
        lease_until is None or lease_until <= datetime.now(UTC)
    )
    return StudioLoadJob(
        load_request_id=row.load_request_id,
        gateway_alias=row.gateway_alias,
        started_at=row.started_at,
        state="failed" if interrupted else cast(_JobState, row.state),
        error=_INTERRUPTED if interrupted else row.error,
        model_id=row.model_id,
        interrupted=interrupted,
        started_by_worker=row.started_by_worker,
        failure_consumed_by_job_id=row.failure_consumed_by_job_id,
    )


async def read_load_job(
    session: AsyncSession,
    endpoint: ModelEndpoint,
    gateway_alias: str | None = None,
) -> StudioLoadJob | None:
    """Read the durable load and lease, optionally for its initiating alias."""
    result = (
        await session.execute(
            sa.select(StudioLoadJobRow, ModelEndpoint.studio_load_expires_at)
            .join(
                ModelEndpoint, ModelEndpoint.endpoint_id == StudioLoadJobRow.endpoint_id
            )
            .where(StudioLoadJobRow.endpoint_id == endpoint.endpoint_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if result is None:
        return None
    job = load_job_snapshot(*result)
    assert job is not None
    return job if gateway_alias is None or job.gateway_alias == gateway_alias else None


def _after_commit(session: AsyncSession, action: Callable[[], None]) -> None:
    """Queue a lifecycle action in its transaction frame, never on savepoint release."""
    sync = session.sync_session
    transaction = (
        sync.get_nested_transaction() or sync.get_transaction() or sync.begin()
    )
    frames = sync.info.setdefault(_COMMIT_ACTIONS_KEY, {})
    frames.setdefault(transaction, []).append(action)


def commit_load_actions(session: Session) -> None:
    """Merge savepoint actions into their parent, or execute committed root actions."""
    frames = session.info.get(_COMMIT_ACTIONS_KEY)
    if not frames:
        return
    nested = session.get_nested_transaction()
    if nested is not None:
        frames.setdefault(nested.parent, []).extend(frames.pop(nested, []))
        return
    transaction = session.get_transaction()
    actions = frames.pop(transaction, [])
    session.info.pop(_COMMIT_ACTIONS_KEY, None)
    for action in actions:
        action()


def discard_load_actions(session: Session, transaction: SessionTransaction) -> None:
    """Discard a rolled-back savepoint's actions, or every action when its root ends."""
    if transaction.parent is None:
        session.info.pop(_COMMIT_ACTIONS_KEY, None)
        return
    frames = session.info.get(_COMMIT_ACTIONS_KEY)
    if frames is not None:
        frames.pop(transaction, None)
        if not frames:
            session.info.pop(_COMMIT_ACTIONS_KEY, None)


@dataclass(frozen=True)
class StudioProgressView:
    """A durable outcome with live Studio progress or a current database use wait."""

    state: _State
    job: StudioLoadJob | None
    progress: StudioLoadProgress | None
    phase: str | None = None


def _model_row(endpoint: ModelEndpoint, gateway_alias: str) -> EndpointModel:
    """Find an available model by its current gateway alias."""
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
    """Refuse control of revoked endpoints and other server kinds."""
    if endpoint.revoked_at is not None:
        raise EndpointRefused("a revoked endpoint cannot be controlled")
    if endpoint.server_kind is not ServerKind.UNSLOTH_STUDIO:
        raise EndpointRefused(
            "only an Unsloth Studio endpoint supports load and unload"
        )


async def _target(
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    endpoint: ModelEndpoint,
) -> ProbeTarget:
    """Resolve the endpoint's current destination and credentials for one operation."""
    target = await _probe_target(endpoint, store, settings, resolver or Resolver())
    if isinstance(target, CatalogUnavailableReason):
        raise EndpointRefused(f"the endpoint is unreachable ({target.value})")
    return target


def _load_transport(transport: EndpointTransport | None) -> EndpointTransport:
    """`/v1/load` and `/v1/unload` can block for minutes; give them a long
    per-read timeout, as `_studio_deadline` bounds the whole call."""
    return transport or HttpxEndpointTransport(timeout=STUDIO_LOAD_TIMEOUT_SECONDS)


def _load_deadline() -> float:
    """Loop time by which a Studio control call started now must end."""
    return asyncio.get_running_loop().time() + STUDIO_LOAD_TIMEOUT_SECONDS


def _snapshot_deadline() -> float:
    """Loop time by which one progress or status snapshot read started now must end:
    the probe's own read bound, since the page asks for one every 2 s."""
    return asyncio.get_running_loop().time() + PROBE_TIMEOUT_SECONDS


@asynccontextmanager
async def _studio_deadline(when: float) -> AsyncIterator[None]:
    """End the Studio work inside, DNS and key read included, by loop time *when*,
    raising a `StudioControlError` the routes and the load task already report."""
    # 2026-11-21, PR 2499 parity (reproduced): httpx's timeout bounds each read, so a
    # server dripping bytes held a load task past its settings lease without end.
    # Review (PR 2529): the date stays, as Code rule 12 asks of a bound beside it.
    allowed = max(when - asyncio.get_running_loop().time(), 0.0)
    deadline = asyncio.timeout_at(when)
    try:
        async with deadline:
            yield
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        raise StudioControlError(
            504, f"Studio did not finish answering within {allowed:.3g} seconds"
        ) from exc


def _sent_secrets(
    api_key: str | None, settings: Mapping[str, object]
) -> tuple[str, ...]:
    """What a request sent that its error must not repeat: the endpoint's key and
    every argument token in *settings*, load options' or a saved request's as stored."""
    # Nothing reads which token is a flag: a key can be shaped like one and sit
    # anywhere, so every token and every part after `=` is a candidate.
    values = [
        part
        for value in settings.values()
        if isinstance(value, (list, tuple))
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
    # JSON accepts NUL and lone surrogates; PostgreSQL text accepts neither.
    message = (
        message.replace("\x00", "\ufffd")
        .encode("utf-8", errors="replace")
        .decode("utf-8")
    )
    if len(message) <= _MAX_ERROR_LENGTH:
        return message
    return message[: _MAX_ERROR_LENGTH - len(_TRUNCATION_SUFFIX)] + _TRUNCATION_SUFFIX


async def cancel_loads(handles: Iterable[asyncio.Task[None]] = ()) -> None:
    """Cancel and await every started load and the given handles, never re-cancelling
    a task already cleaning up after its own cancel."""
    loop = asyncio.get_running_loop()
    tasks = {*handles, *(task for task in _started_loads if task.get_loop() is loop)}
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def evict_job(
    session: AsyncSession,
    jobs: dict[UUID, asyncio.Task[None]],
    endpoint_id: UUID,
    *,
    gateway_alias: str | None = None,
    load_request_id: str | None = None,
    clear_loaded: bool = False,
) -> None:
    """Retire a matching durable request and cancel its handle only on commit; an
    unload passes `clear_loaded`, since Studio no longer holds what the flags say."""
    endpoint = await session.get(ModelEndpoint, endpoint_id, with_for_update=True)
    row = await session.get(
        StudioLoadJobRow, endpoint_id, with_for_update=True, populate_existing=True
    )
    if (
        row is None
        or (gateway_alias is not None and row.gateway_alias != gateway_alias)
        or (load_request_id is not None and row.load_request_id != load_request_id)
    ):
        return
    await session.delete(row)
    if clear_loaded:
        await _clear_loaded_flags(session, endpoint_id)
    if endpoint is not None:
        endpoint.studio_load_expires_at = None
    task = jobs.get(endpoint_id)
    if task is not None:

        def cancel() -> None:
            """Cancel only the handle captured for the committed retirement."""
            if jobs.get(endpoint_id) is task:
                jobs.pop(endpoint_id, None)
            task.cancel()

        _after_commit(session, cancel)
    await session.flush()


def load_options_for(
    endpoint: ModelEndpoint, model: EndpointModel
) -> StudioLoadOptionsRead | None:
    """The Studio launcher's prefill; null for every other server kind."""
    if endpoint.server_kind is not ServerKind.UNSLOTH_STUDIO:
        return None
    requested = None
    if model.requested_load_options:
        # Saved prefill can predate this schema; execution still validates it.
        with suppress(ValidationError):
            requested = StudioLoadRequest.model_validate(model.requested_load_options)
    return StudioLoadOptionsRead(
        requested=requested,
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


def verify_loaded_settings(
    model_id: str, options: StudioLoadOptions, live: StudioStatus
) -> None:
    """Refuse a load whose observed model, context, lanes or build differs."""
    # Review (Codex, PR 766, compare the optional settings Studio reports): left out
    # by the principal's call. KV cache and speculative modes are picked from fixed
    # choices, and the run records the values Studio reports, so a round is never
    # mislabelled by them; refusing the load for them adds a gate for an edge case.
    expected: dict[str, tuple[object, object]] = {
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


async def _wait_for_endpoint(
    sessionmaker: async_sessionmaker[AsyncSession], endpoint_id: UUID
) -> None:
    """Wait for running trials on their events, bounded by the existing use deadline."""
    # polling-allowed: lease-expiry _wait_for_endpoint one-shot 900 s deadline
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SETTINGS_WAIT_SECONDS
    last_busy = False
    with worker_wakes.subscription(
        [_STUDIO_IN_USE_JOBS, f"studio-in-use:{endpoint_id}"]
    ) as changed:
        while True:
            changed.clear()
            async with sessionmaker() as session:
                busy = await _endpoint_in_use(session, endpoint_id)
            remaining = deadline - loop.time()
            if busy:
                worker_wakes.require_available()
                if remaining <= 0:
                    raise StudioControlError(
                        409,
                        "Settings were saved but the server is still serving "
                        "running trials. Try again when they finish.",
                    )
            if busy != last_busy:
                last_busy = busy
                try:
                    await _wake_endpoint_pages(sessionmaker, endpoint_id)
                except Exception:
                    logger.warning("waking pages for %s failed", endpoint_id)
            if not busy:
                return
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except TimeoutError:
                # A release may have committed before its notice was delivered.
                continue


async def _owned_load(
    session: AsyncSession,
    endpoint_id: UUID,
    load_request_id: str,
    lease_until: datetime,
    *,
    lock: bool = False,
    allow_expired: bool = False,
) -> tuple[ModelEndpoint, StudioLoadJobRow] | None:
    """Return a current loading request and endpoint, optionally fenced to commit."""
    endpoint = await session.scalar(
        sa.select(ModelEndpoint)
        .options(selectinload(ModelEndpoint.slot), selectinload(ModelEndpoint.models))
        .where(ModelEndpoint.endpoint_id == endpoint_id)
        .execution_options(populate_existing=True)
    )
    if endpoint is None:
        return None
    if lock:
        await _lock(session, endpoint)
        await session.refresh(
            endpoint, ["studio_load_expires_at"], with_for_update=True
        )
    else:
        await session.refresh(endpoint, ["studio_load_expires_at"])
    statement = sa.select(StudioLoadJobRow).where(
        StudioLoadJobRow.endpoint_id == endpoint_id,
        StudioLoadJobRow.load_request_id == load_request_id,
        StudioLoadJobRow.state == "loading",
    )
    if lock:
        statement = statement.with_for_update()
    row = await session.scalar(statement.execution_options(populate_existing=True))
    if (
        row is None
        or endpoint.revoked_at is not None
        or endpoint.studio_load_expires_at != lease_until
        or (not allow_expired and lease_until <= datetime.now(UTC))
    ):
        return None
    return endpoint, row


async def _watch_load(
    sessionmaker: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    load_request_id: str,
    lease_until: datetime,
    changed: asyncio.Event,
    task: asyncio.Task[None],
) -> None:
    """Cancel a task only on a committed retirement, replacement or revocation."""
    delay = 1.0
    while True:
        changed.clear()
        # A lost listener is no committed fact: wait for the next wake, no backoff.
        if not worker_wakes.available:
            await changed.wait()
            continue
        try:
            async with sessionmaker() as session:
                current = (
                    await session.execute(
                        sa.select(
                            StudioLoadJobRow.load_request_id,
                            StudioLoadJobRow.state,
                            ModelEndpoint.revoked_at,
                            ModelEndpoint.studio_load_expires_at,
                        )
                        .join(
                            ModelEndpoint,
                            ModelEndpoint.endpoint_id == StudioLoadJobRow.endpoint_id,
                        )
                        .where(StudioLoadJobRow.endpoint_id == endpoint_id)
                    )
                ).one_or_none()
        except Exception:
            logger.exception(
                "load cancellation read failed for endpoint %s", endpoint_id
            )
            # polling-allowed: retry _watch_load failure-only backoff, ends with task
            # Review (backoff has no ceiling), shown invalid: a wake or the task ending
            # ends the wait. An unseen retirement only lets a retired load run on and
            # _owned_load refuses its outcome, so the result stays correct.
            # A failed read is no committed fact, but its wake is spent: read again.
            with suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), timeout=delay)
            delay *= 2
            continue
        delay = 1.0
        if (
            current is not None
            and current[0] == load_request_id
            and current[1] != "loading"
        ):
            return
        # Expiry gates new work; it must not cut an applied gateway write
        # off from its fenced catalog commit. Committed ownership changes do.
        if (
            current is None
            or current[0] != load_request_id
            or current[2] is not None
            or current[3] != lease_until
        ):
            task.cancel()
            return
        await changed.wait()


async def _finish_load(
    sessionmaker: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    load_request_id: str,
    lease_until: datetime,
    state: _JobState,
    error: str | None,
    *,
    clear_loaded: bool = False,
    expected_routing: tuple[str | None, str | None] | None = None,
) -> None:
    """Commit a fenced outcome, stale-flag cleanup and lease release together."""
    async with sessionmaker() as session:
        owned = await _owned_load(
            session,
            endpoint_id,
            load_request_id,
            lease_until,
            lock=True,
            allow_expired=state != "loaded",
        )
        if owned is None:
            return
        endpoint, row = owned
        await _mark_terminal(
            session,
            endpoint,
            row,
            state,
            error,
            clear_loaded=clear_loaded
            and (
                expected_routing is None
                or routing_snapshot(endpoint) == expected_routing
            ),
        )
        await session.commit()


async def _finish_with_backoff(
    sessionmaker: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    load_request_id: str,
    lease_until: datetime,
    state: _JobState,
    error: str | None,
    *,
    clear_loaded: bool = False,
    expected_routing: tuple[str | None, str | None] | None = None,
) -> None:
    """Retry a failed terminal commit with backoff until its existing lease expires."""
    # polling-allowed: retry terminal-commit failure-only, ends with the lease
    delay = 1.0
    while True:
        try:
            await _finish_load(
                sessionmaker,
                endpoint_id,
                load_request_id,
                lease_until,
                state,
                error,
                clear_loaded=clear_loaded,
                expected_routing=expected_routing,
            )
            return
        except Exception:
            logger.exception("finishing the Studio load failed for %s", endpoint_id)
        left = (lease_until - datetime.now(UTC)).total_seconds()
        if left <= 0:
            return
        await asyncio.sleep(min(delay, left))
        delay *= 2


async def _clear_loaded_flags(session: AsyncSession, endpoint_id: UUID) -> None:
    """Mark no alias loaded and advance the fact fence, in the caller's transaction."""
    await session.execute(
        sa.update(EndpointModel)
        .where(
            EndpointModel.endpoint_id == endpoint_id,
            EndpointModel.loaded.is_distinct_from(False),
        )
        .values(loaded=False)
    )
    await _invalidate_studio_lane_facts(session, endpoint_id)


async def _mark_terminal(
    session: AsyncSession,
    endpoint: ModelEndpoint,
    row: StudioLoadJobRow,
    state: _JobState,
    error: str | None,
    *,
    clear_loaded: bool = False,
) -> None:
    """Write the outcome and lease release under the caller's request fence."""
    if clear_loaded:
        await _clear_loaded_flags(session, endpoint.endpoint_id)
    row.state, row.error = state, error
    endpoint.studio_load_expires_at = None
    wake_dispatcher_on_commit(session.sync_session)


async def _refresh_loaded(
    sessionmaker: async_sessionmaker[AsyncSession],
    endpoint_id: UUID,
    load_request_id: str,
    lease_until: datetime,
    routing: tuple[str | None, str | None],
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    proxy: LiteLlmProxyClient | None,
    target: ProbeTarget,
    options: StudioLoadOptions,
    sent_secrets: tuple[str, ...],
) -> bool:
    """Refresh and verify the owning request, committing its outcome with facts; False
    when it no longer owns the row (a lapsed lease included), so nothing was written."""
    deadline = asyncio.get_running_loop().time() + max(
        0.0, (lease_until - datetime.now(UTC)).total_seconds()
    )
    async with sessionmaker() as snapshot_session:
        snapshot = await _owned_load(
            snapshot_session, endpoint_id, load_request_id, lease_until
        )
        if snapshot is None:
            return False
        observed_endpoint, observed_row = snapshot
        model_id = observed_row.model_id
        snapshot_session.expunge_all()

    probed = None
    error: str | None = None
    try:
        if routing_snapshot(observed_endpoint) != routing:
            raise EditSuperseded("endpoint routing changed during load")
        async with _studio_deadline(deadline):
            probed = await probe_now(
                observed_endpoint, settings, store, resolver, transport
            )
        # A newer successful catalog may supersede even a failed probe at merge.
        # Verify outside row locks before that path can accept the load's outcome.
        async with _studio_deadline(deadline):
            live = await fetch_status(_load_transport(transport), target)
        verify_loaded_settings(model_id, options, live)
    except StudioControlError as exc:
        error = _truncate_error(exc.message, sent_secrets)
    except EditSuperseded:
        error = "endpoint routing changed during load"
    except Exception as exc:
        error = _truncate_error(
            f"model loaded but the endpoint refresh failed: {exc}", sent_secrets
        )

    async with sessionmaker() as session:
        owned = await _owned_load(
            session,
            endpoint_id,
            load_request_id,
            lease_until,
            lock=True,
            # Review (lapse is interrupted), shown invalid: the deadline ends at the
            # lease, so a timeout is a failure to record; interrupting it would reload
            # an endpoint that never answers and record no failure.
            allow_expired=error is not None,
        )
        if owned is None:
            return False
        endpoint, row = owned
        state: Literal["loaded", "failed"] = "failed"
        partial_refusal = False
        try:
            if routing_snapshot(endpoint) != routing:
                raise EditSuperseded("endpoint routing changed during load")
            if probed is not None:
                try:
                    _refreshed, probe = await refresh_endpoint(
                        session,
                        store,
                        settings,
                        proxy,
                        endpoint,
                        transport=transport,
                        resolver=resolver,
                        expected_routing=routing,
                        prior_probe=probed,
                    )
                    if not probe.ok:
                        reason = probe.reason.value if probe.reason else "unknown"
                        raise StudioControlError(
                            409,
                            f"model loaded but the post-load probe failed: {reason}",
                        )
                except EditSuperseded:
                    raise
                except EndpointRefused as exc:
                    # A partial gateway refusal preserves its catalog writes, as before.
                    partial_refusal = True
                    if (
                        isinstance(exc, ProbeSuperseded)
                        and endpoint.last_probe_at is None
                    ):
                        raise StudioControlError(
                            409,
                            "model loaded, but a newer refresh left the endpoint "
                            "without models; refresh models",
                        ) from exc
            if error is None:
                state = "loaded"
        except StudioControlError as exc:
            error = _truncate_error(exc.message, sent_secrets)
        except EditSuperseded:
            error = "endpoint routing changed during load"
        await _mark_terminal(
            session,
            endpoint,
            row,
            state,
            error,
            clear_loaded=state != "loaded" and routing_snapshot(endpoint) == routing,
        )
        try:
            await session.commit()
        except Exception as exc:
            if partial_refusal:
                raise StudioControlError(
                    409, f"model loaded but the partial refresh commit failed: {exc}"
                ) from exc
            raise
    return True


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
    jobs: dict[UUID, asyncio.Task[None]],
    sessionmaker: async_sessionmaker[AsyncSession],
    remember: bool = True,
    started_by_worker: bool = False,
) -> StudioLoadJob:
    """Reserve identity and lease together; start the task only on outer commit."""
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
    await session.refresh(endpoint, ["studio_load_expires_at"], with_for_update=True)
    if (
        endpoint.studio_load_expires_at is not None
        and endpoint.studio_load_expires_at > datetime.now(UTC)
    ):
        raise EndpointRefused("a load is already in progress for this endpoint")
    options.to_request(model.model_id, "validate")
    if remember:
        # Failed loads retain explicit intent for the next owner's request.
        model.requested_load_options = StudioLoadRequest.model_validate(
            {
                "context_length": options.context_length,
                "lanes": options.lanes,
                "gguf_variant": options.gguf_variant,
                **options.settings,
            }
        ).model_dump()
    now = datetime.now(UTC)
    lease_until = now + timedelta(seconds=_SETTINGS_LEASE_SECONDS)
    endpoint.studio_load_expires_at = lease_until
    endpoint_id, owner_id = endpoint.endpoint_id, endpoint.user_id
    load_request_id = f"req-{_secrets.token_hex(8)}"
    row = await session.get(
        StudioLoadJobRow, endpoint_id, with_for_update=True, populate_existing=True
    )
    if row is None:
        row = StudioLoadJobRow(endpoint_id=endpoint_id)
        session.add(row)
    row.load_request_id = load_request_id
    row.gateway_alias = gateway_alias
    row.model_id = model.model_id
    row.started_at = now
    row.state, row.error = "loading", None
    row.started_by_worker = started_by_worker
    row.failure_consumed_by_job_id = None
    await session.flush()
    job = load_job_snapshot(row, lease_until)
    assert job is not None
    routing = routing_snapshot(endpoint)

    async def run() -> None:
        """Re-read the committed reservation and destination, then run the load."""
        load_sent = False
        finished = False
        cancelled = False
        lapsed = False
        sent_secrets = _sent_secrets(None, options.settings)
        error = _INTERRUPTED
        task = asyncio.current_task()
        assert task is not None
        with worker_wakes.subscription([f"endpoints:{owner_id}"]) as changed:
            watch = asyncio.create_task(
                _watch_load(
                    sessionmaker,
                    endpoint_id,
                    load_request_id,
                    lease_until,
                    changed,
                    task,
                )
            )
            try:
                worker_wakes.require_available()
                await _wait_for_endpoint(sessionmaker, endpoint_id)
                async with sessionmaker() as route_session:
                    owned = await _owned_load(
                        route_session, endpoint_id, load_request_id, lease_until
                    )
                    if owned is None:
                        return
                    current_endpoint, current_row = owned
                    _guard_studio(current_endpoint)
                    if routing_snapshot(current_endpoint) != routing:
                        raise EndpointRefused("endpoint routing changed before load")
                    current_model = next(
                        (
                            item
                            for item in current_endpoint.models
                            if item.model_id == current_row.model_id
                            and item.disappeared_at is None
                        ),
                        None,
                    )
                    if current_model is None:
                        raise EndpointRefused(
                            "the requested model is no longer available"
                        )
                    model_id = current_row.model_id
                    route_session.expunge_all()
                options.to_request(model_id, load_request_id)
                async with _studio_deadline(_load_deadline()):
                    target = await _target(store, settings, resolver, current_endpoint)
                    sent_secrets = _sent_secrets(target.api_key, options.settings)
                    load_sent = True
                    await load_model(
                        _load_transport(transport),
                        target,
                        options,
                        model_id,
                        load_request_id,
                    )
                try:
                    finished = await _refresh_loaded(
                        sessionmaker,
                        endpoint_id,
                        load_request_id,
                        lease_until,
                        routing,
                        store,
                        settings,
                        resolver,
                        transport,
                        proxy,
                        target,
                        options,
                        sent_secrets,
                    )
                except StudioControlError:
                    raise
                except Exception as exc:
                    raise StudioControlError(
                        409, f"model loaded but the endpoint refresh failed: {exc}"
                    ) from exc
                # Not owned any more: end interrupted, as a cancel does, never failed.
                lapsed = not finished
            except StudioControlError as exc:
                error = _truncate_error(exc.message, sent_secrets)
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception as exc:
                error = _truncate_error(str(exc), sent_secrets)
                logger.exception(
                    "load failed for endpoint %s alias %s", endpoint_id, gateway_alias
                )
            finally:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
                if not finished:
                    await _finish_with_backoff(
                        sessionmaker,
                        endpoint_id,
                        load_request_id,
                        lease_until,
                        "loading" if cancelled or lapsed else "failed",
                        error,
                        clear_loaded=load_sent,
                        expected_routing=routing,
                    )

    def start() -> None:
        """Register only the task handle after its durable reservation commits."""
        previous = jobs.get(endpoint_id)
        task = asyncio.create_task(run())
        jobs[endpoint_id] = task
        _started_loads.add(task)
        task.add_done_callback(_started_loads.discard)
        if previous is not None:
            previous.cancel()

        def retire(done: asyncio.Task[None]) -> None:
            """Remove this completed handle unless a newer request replaced it."""
            if jobs.get(endpoint_id) is done:
                jobs.pop(endpoint_id, None)
            if not done.cancelled() and (failure := done.exception()) is not None:
                logger.error(
                    "Studio load task failed for %s", endpoint_id, exc_info=failure
                )

        task.add_done_callback(retire)

    _after_commit(session, start)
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
    jobs: dict[UUID, asyncio.Task[None]],
) -> ModelEndpoint:
    """Unload one alias's model from Studio and refresh the catalog; a reconnect that
    voided it mid-probe still answers success, with the voided endpoint."""
    # Review (Devin, PR 2529): the lock wait stays unbounded. Only the owner's own
    # refresh, create or edit holds it unbounded, keeping the per-read bound PR 2499
    # chose for requests the owner waits on; a dripping server stalls only that owner.
    await _lock(session, endpoint)
    _guard_studio(endpoint)
    model = _model_row(endpoint, gateway_alias)
    observed = await read_load_job(session, endpoint, gateway_alias)
    deadline = _load_deadline()
    async with _studio_deadline(deadline):
        target = await _target(store, settings, resolver, endpoint)
        try:
            await unload_model(_load_transport(transport), target, model.model_id)
        except StudioControlError as exc:
            # Studio's text reaches the route, so mask the key in it here.
            # Review finding shown invalid (scrub other errors too): the route maps only
            # StudioControlError to a detail; anything else is main.py's bare "Internal
            # Server Error", and a transport error names the URL, never the key header.
            secrets = _sent_secrets(target.api_key, {})
            raise StudioControlError(
                exc.status_code, _truncate_error(exc.message, secrets)
            ) from exc
    if observed is not None:
        try:
            bind = session.bind
            if bind is None:
                raise RuntimeError("Studio unload requires a bound database engine")
            engine = bind.engine if isinstance(bind, AsyncConnection) else bind
            retirement_sessions = async_sessionmaker(
                engine, expire_on_commit=False, autoflush=False
            )
            # Review (unload needs a second pool connection), shown invalid: the request
            # holds only its advisory lock and retirement's row locks release before
            # probe I/O; a saturated pool waits its 30 s, a failed checkout is the 502.
            async with retirement_sessions() as retirement:
                await evict_job(
                    retirement,
                    jobs,
                    endpoint.endpoint_id,
                    gateway_alias=gateway_alias,
                    load_request_id=observed.load_request_id,
                    clear_loaded=True,
                )
                await retirement.commit()
        except Exception as exc:
            logger.exception(
                "retiring an unloaded Studio request failed for %s",
                endpoint.endpoint_id,
            )
            raise StudioControlError(
                502,
                "Studio unloaded the model but its pending load could not be retired; "
                "try unloading again",
            ) from exc
        # Cancellation cleanup takes our advisory lock; do not await its task here.
        await session.refresh(endpoint, ["studio_load_expires_at"])
    # The refresh runs under the endpoint's lock, so it shares the unload's deadline;
    # past it, the error says the unload itself worked.
    try:
        async with _studio_deadline(deadline):
            probed = await probe_now(endpoint, settings, store, resolver, transport)
    except StudioControlError as exc:
        raise StudioControlError(
            exc.status_code,
            "Studio unloaded the model but did not finish answering the refresh "
            "after it; the model list updates at the next refresh",
        ) from exc
    # The gateway writes run past the deadline: cut, they would orphan a deployment.
    try:
        refreshed, _ = await refresh_endpoint(
            session,
            store,
            settings,
            proxy,
            endpoint,
            transport=transport,
            resolver=resolver,
            prior_probe=probed,
        )
    except ProbeSuperseded:
        # A relay reconnect (it skips the advisory lock) voided the catalog mid-probe.
        return endpoint
    return refreshed


async def progress(
    session: AsyncSession,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    endpoint: ModelEndpoint,
    gateway_alias: str,
) -> StudioProgressView:
    """Read the durable outcome, deriving current use waits and live Studio progress."""
    _guard_studio(endpoint)
    tracked = await read_load_job(session, endpoint)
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
            and row.model_id == job.model_id
            and row.disappeared_at is None
        ),
        None,
    ) or _model_row(endpoint, gateway_alias)
    if job is not None and job.interrupted:
        return StudioProgressView(state="failed", job=job, progress=None)
    if tracked is not None and tracked.state == "loading" and job is None:
        return StudioProgressView(state="idle", job=None, progress=None)
    if job is not None and job.state == "loading":
        if await _endpoint_in_use(session, endpoint.endpoint_id):
            return StudioProgressView(
                state="loading", job=job, progress=None, phase=_WAITING
            )
        try:
            async with _studio_deadline(_snapshot_deadline()):
                target = await _target(store, settings, resolver, endpoint)
                live = await fetch_load_progress(
                    transport or HttpxEndpointTransport(), target
                )
        except Exception:
            logger.debug("load progress unavailable for %s", job.load_request_id)
            live = None
        return StudioProgressView(state="loading", job=job, progress=live)
    default_transport = transport or HttpxEndpointTransport()
    api_key: str | None = None
    # Review (should one deadline cover all three reads? no): each read gets its own
    # probe bound from `_snapshot_deadline`, which exists to end a read that never ends.
    try:
        async with _studio_deadline(_snapshot_deadline()):
            target = await _target(store, settings, resolver, endpoint)
        api_key = target.api_key
        async with _studio_deadline(_snapshot_deadline()):
            live = await fetch_load_progress(default_transport, target)
        async with _studio_deadline(_snapshot_deadline()):
            live_status = await fetch_status(default_transport, target)
    except Exception as exc:
        if job is not None and job.state == "failed":
            return StudioProgressView(state="failed", job=job, progress=None)
        # Studio's text reaches the route, so mask the key and saved tokens here.
        failure = (
            exc
            if isinstance(exc, StudioControlError)
            else StudioControlError(502, f"Studio unreachable: {exc}")
        )
        # The saved request as stored, unvalidated, so a row the schema now refuses
        # still has its tokens masked rather than turning this into a 500.
        secrets = _sent_secrets(api_key, model.requested_load_options or {})
        raise StudioControlError(
            failure.status_code, _truncate_error(failure.message, secrets)
        ) from exc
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
                if job is not None and job.state == "failed":
                    return StudioProgressView(state="failed", job=job, progress=live)
                failed = StudioLoadJob(
                    "untracked",
                    gateway_alias,
                    datetime.now(UTC),
                    state="failed",
                    error=_truncate_error(
                        exc.message, _sent_secrets(target.api_key, options.settings)
                    ),
                )
                return StudioProgressView(state="failed", job=failed, progress=live)
            if job is not None and job.state == "failed":
                # An omitted argument list means empty; None is a report Studio sent and
                # `reported_load_settings` discarded, which may hold old arguments.
                sent_settings = load_request_fields(options.settings)
                reported_settings = load_request_fields(live_status.load_settings)
                if live_status.load_settings is None or any(
                    reported_settings.get(name) != requested
                    for name, requested in sent_settings.items()
                ):
                    return StudioProgressView(state="failed", job=job, progress=live)
        state: _State = "loaded"
    elif job is not None and job.state == "failed":
        return StudioProgressView(state="failed", job=job, progress=live)
    elif live.phase is not None:
        state = "loading"
    else:
        state = "idle"
    return StudioProgressView(
        state=state,
        job=job
        if state == "loaded" and job is not None and job.state != "failed"
        else None,
        progress=live,
    )
