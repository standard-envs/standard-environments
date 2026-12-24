"""Per-Studio-endpoint lane admission (ticket 415 layer 3): cap concurrent
trials at the loaded model's probed `parallel_slots`; queue the rest."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.base import uuid_array
from ge_api.db.load_setting_columns import load_setting_columns, load_settings_from
from ge_api.db.sampling_columns import sampling_columns, sampling_from
from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSeatCredential,
    JobSubmission,
    ModelEndpoint,
)
from ge_api.db.tables import (
    StudioLoadJob as StudioLoadJobRow,
)
from ge_api.services.endpoints import (
    JOB_MODEL_SERVED,
    JOB_MODELS,
    EndpointNotFound,
    EndpointRefused,
    Resolver,
    _probe_target,
    owned_alias_facts,
    self_hosted_route_refusal,
    self_hosted_seat_refusal,
)
from ge_api.services.studio_control import (
    StudioLoadJob,
    begin_load,
    load_job_snapshot,
    read_load_job,
    saved_load_options,
    verify_loaded_settings,
)
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.self_hosted_probe import EndpointTransport, HttpxEndpointTransport
from ge_core.adapters.studio_control import (
    StudioControlError,
    StudioLoadOptions,
    StudioStatus,
)
from ge_core.adapters.studio_control import status as fetch_status
from ge_core.config import Settings
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.models.load_settings import LOAD_SETTINGS, configuration_settings
from ge_core.models.self_hosted import ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_worker.store import claim_readiness_conditions, job_id_filter

logger = logging.getLogger(__name__)

#: Server kinds whose probe reports a lane count; every other kind's
#: `parallel_slots` is always None and carries no ceiling.
LANE_BEARING_SERVER_KINDS = (ServerKind.UNSLOTH_STUDIO, ServerKind.LLAMACPP)

#: A live Studio status refresh is throttled to once per endpoint per this
#: many seconds (415 finding 1); the principal edits endpoints from Studio's
#: own UI, which never writes back to our database.
STUDIO_LANE_REFRESH_SECONDS = 30


#: One model of one server and its lane count.
type SeatModel = tuple[UUID, str, int | None]


@dataclass(frozen=True)
class StudioTickAdmission:
    """One tick's snapshot: PENDING jobs that must wait, reservations for
    those that may claim, and jobs a failed Studio load dooms (423)."""

    blocked_job_ids: list[UUID] = field(default_factory=list)
    reservations: dict[UUID, int] = field(default_factory=dict)
    wait_reasons: dict[UUID, str] = field(default_factory=dict)
    #: job_id -> (error, retryable) for a failed or timed-out Studio load.
    load_failures: dict[UUID, tuple[str, bool]] = field(default_factory=dict)
    #: job_id -> (endpoint_id, load_request_id) for a durable failure to consume.
    failure_claims: dict[UUID, tuple[UUID, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class _LoadOutcome:
    """Wait (a load started, in flight, or queued behind another) or fail
    (the load failed or timed out) for one unloaded target."""

    reason: str
    failed: bool = False
    retryable: bool = True
    job: StudioLoadJob | None = None


def _trial_count(config: dict) -> int:
    attempts = int(config.get("n_attempts") or 1)
    return max(1, attempts) * max(1, len(config.get("agents") or []))


def _conservative_lanes(config: dict, parallel_slots: int | None) -> int:
    """A missing stamp is charged the reconstructed trial count capped at
    the ceiling; a config too malformed to reconstruct is fail-closed to
    the full ceiling instead (round-1 addendum, CodeRabbit fallback formula)."""
    ceiling = parallel_slots or 0
    try:
        trial_count = _trial_count(config)
    except (TypeError, ValueError):
        return ceiling or 1
    return min(trial_count, ceiling) if ceiling else trial_count


def _team_lanes(seats: Mapping[SeatModel, int]) -> dict[UUID, int]:
    """The lanes a team holds on each server for its whole run: one for each agent, as
    all may call at once, and for each model there never more than the model has."""
    lanes: dict[UUID, int] = defaultdict(int)
    for (endpoint_id, _alias, slots), agents in seats.items():
        lanes[endpoint_id] += min(agents, slots) if slots else agents
    return lanes


def _is_quota_waiting(external_ref: str | None) -> bool:
    """Mirrors `store.quota_waiting_count`: a RUNNING row with no Batch job
    launched yet, paced by the project quota -- it holds no execution slot."""
    if not external_ref:
        return False
    try:
        payload = json.loads(external_ref)
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    live = (
        payload.get("grader")
        if payload.get("phase") == "grader"
        else payload.get("agent")
    )
    if not isinstance(live, dict):
        return False
    return live.get("job_name") is None and live.get("quota_held_at") is not None


async def _used_lanes_by_endpoint(session: AsyncSession) -> dict[UUID, int]:
    """Lanes reserved by RUNNING jobs that actually hold an execution slot.

    A missing `n_concurrent_trials` stamp (a legacy row, or a launch that
    raced this feature) is charged conservatively at `min(trial_count,
    parallel_slots)` rather than zero (finding 2). A row with no slot at all
    -- `terminal_status` set (ingestion retry), or a GCP Batch quota-wait
    with no Batch job yet -- is charged zero (finding 4).
    """
    rows = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.harbor_job_config,
                JobSubmission.terminal_status,
                JobSubmission.external_ref,
                EndpointModel.endpoint_id,
                EndpointModel.gateway_alias,
                EndpointModel.parallel_slots,
                JOB_MODELS.c.seat,
            )
            .select_from(JobSubmission)
            # Review finding shown invalid: a claimed team counts before its launch, as
            # `add_team_rows` stores its seats' routes in the transaction of the job.
            .join(JOB_MODELS, sa.true())
            .join(EndpointModel, JOB_MODEL_SERVED)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .where(
                JobSubmission.status == RunStatus.RUNNING,
                ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
            )
        )
    ).tuples()
    used: dict[UUID, int] = defaultdict(int)
    counted: set[tuple[UUID, UUID, str]] = set()
    teams: dict[UUID, Counter[SeatModel]] = defaultdict(Counter)
    for (
        job_id,
        config,
        terminal_status,
        external_ref,
        endpoint_id,
        alias,
        parallel_slots,
        seat,
    ) in rows:
        if terminal_status is not None or _is_quota_waiting(external_ref):
            continue
        if seat:
            # Review finding shown invalid: no judge is charged beside a team's agents.
            # A launch refuses a team's self-hosted judge (`_team_judge`), and a
            # regrade has a judge and no agents.
            teams[job_id][endpoint_id, alias, parallel_slots] += 1
            continue
        if (job_id, endpoint_id, alias) in counted:
            continue  # one model as agent and judge is one lane
        counted.add((job_id, endpoint_id, alias))
        stamped = config.get(LANE_RESERVATION_KEY)
        if stamped is not None:
            used[endpoint_id] += int(stamped)
        else:
            used[endpoint_id] += _conservative_lanes(config, parallel_slots)
    for seats in teams.values():
        for endpoint_id, lanes in _team_lanes(seats).items():
            used[endpoint_id] += lanes
    return dict(used)


async def _candidate_endpoint_ids(
    session: AsyncSession, deployment: str | None = None
) -> set[UUID]:
    rows = await session.execute(
        sa.select(EndpointModel.endpoint_id)
        .select_from(JobSubmission)
        .join(JOB_MODELS, sa.true())
        .join(EndpointModel, JOB_MODEL_SERVED)
        .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
        .where(
            *claim_readiness_conditions(datetime.now(UTC), deployment),
            ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
        )
        .distinct()
    )
    return {row[0] for row in rows}


async def _available_lane_endpoints(
    session: AsyncSession, endpoint_ids: set[UUID]
) -> set[UUID]:
    """Test candidate rows without retaining locks or flushing session changes."""
    connection = await session.connection()
    # Session.begin_nested() flushes pending ORM state before creating its savepoint.
    # Rollback releases this check's row lock; the outer admission lock remains held.
    await connection.exec_driver_sql("SAVEPOINT studio_lane_availability")
    try:
        return set(
            await connection.scalars(
                sa.select(ModelEndpoint.endpoint_id)
                .where(ModelEndpoint.endpoint_id.in_(endpoint_ids))
                .with_for_update(of=ModelEndpoint, skip_locked=True)
            )
        )
    finally:
        await connection.exec_driver_sql(
            "ROLLBACK TO SAVEPOINT studio_lane_availability"
        )
        await connection.exec_driver_sql("RELEASE SAVEPOINT studio_lane_availability")


async def _refresh_lane_facts(
    session: AsyncSession,
    endpoint_ids: set[UUID],
    *,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    refresh_deadline: float | None = None,
) -> None:
    """Best-effort live `/v1/status` refresh before judging candidates, so a
    model the principal unloaded from Studio's own UI is not admitted on
    stale `endpoint_models` facts (415 finding 1). Throttled per endpoint;
    an unreachable server keeps the stored facts and logs once.
    """
    loop = asyncio.get_running_loop()
    # One window per tick: every pass under the admission lock shares the first's end.
    when = refresh_deadline or loop.time() + STUDIO_LANE_REFRESH_SECONDS
    if not endpoint_ids or when <= loop.time():
        return
    due_before = datetime.now(UTC) - timedelta(seconds=STUDIO_LANE_REFRESH_SECONDS)
    endpoint_rows = (
        await session.execute(
            sa.select(ModelEndpoint, ModelEndpoint.studio_loaded_facts_version)
            .where(
                ModelEndpoint.endpoint_id.in_(endpoint_ids),
                sa.or_(
                    ModelEndpoint.studio_lane_refreshed_at.is_(None),
                    ModelEndpoint.studio_lane_refreshed_at <= due_before,
                ),
            )
            .order_by(ModelEndpoint.studio_lane_refreshed_at.asc().nulls_first())
            .options(selectinload(ModelEndpoint.slot))
        )
    ).all()
    if not endpoint_rows:
        return
    due_ids = {endpoint.endpoint_id for endpoint, _version in endpoint_rows}
    # Busy due rows skip HTTP and are judged on committed facts, as main judges
    # a throttled endpoint. They stay due; the publication fence covers later locks.
    available = await _available_lane_endpoints(session, due_ids)
    if not available:
        return
    # 2026-11-21, PR 2499 parity (reproduced): a server dripping bytes under the 10 s
    # per-read bound held this pass, and the admission lock, without end.
    # Review (PR 2529): the date stays, as Code rule 12 asks of a bound beside it.
    observations: list[tuple[ModelEndpoint, int, datetime, StudioStatus | None]] = []
    deadline = asyncio.timeout_at(when)
    try:
        async with deadline:
            # Least recently refreshed first, so one endpoint that holds the pass
            # cannot keep the others behind it from ever being reached.
            for endpoint, version in endpoint_rows:
                if endpoint.endpoint_id not in available:
                    continue
                live = None
                try:
                    live = await _refresh_one(
                        endpoint,
                        store=store,
                        settings=settings,
                        resolver=resolver,
                        transport=transport,
                    )
                finally:
                    observations.append((endpoint, version, datetime.now(UTC), live))
    except TimeoutError:
        if not deadline.expired():
            raise
        # Endpoints not reached keep their stored facts and are due next tick.
        logger.warning(
            "Studio lane refresh did not finish within %s seconds",
            STUDIO_LANE_REFRESH_SECONDS,
        )
    for endpoint, version, refreshed_at, live in observations:
        await _publish_lane_observation(session, endpoint, version, refreshed_at, live)
    await session.flush()


async def _refresh_one(
    endpoint: ModelEndpoint,
    *,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
) -> StudioStatus | None:
    """Read one live status without staging facts or holding database row locks."""
    try:
        target = await _probe_target(endpoint, store, settings, resolver or Resolver())
        if isinstance(target, CatalogUnavailableReason):
            logger.warning(
                "Studio lane refresh unreachable for endpoint %s: %s",
                endpoint.endpoint_id,
                target.value,
            )
            return None
        return await fetch_status(transport or HttpxEndpointTransport(), target)
    except Exception as exc:  # noqa: BLE001 -- best-effort, stored facts stand
        logger.warning(
            "Studio lane refresh failed for endpoint %s: %s",
            endpoint.endpoint_id,
            type(exc).__name__,
        )
        return None


async def _publish_lane_observation(
    session: AsyncSession,
    endpoint: ModelEndpoint,
    version: int,
    refreshed_at: datetime,
    live: StudioStatus | None,
) -> None:
    """Stamp reached attempts without stale facts, retaining any newer attempt time."""
    owned = (
        await session.execute(
            sa.select(
                ModelEndpoint.studio_loaded_facts_version,
                ModelEndpoint.studio_lane_refreshed_at,
            )
            .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
            # API refresh can hold this row across gateway I/O after its flush;
            # skip rather than hold global admission on that network work.
            .with_for_update(of=ModelEndpoint, skip_locked=True)
        )
    ).one_or_none()
    if owned is None:
        return
    current_version, current_stamp = owned
    # Both scalars came from the locked row; keep a later attempt's cooldown.
    latest_stamp = (
        refreshed_at if current_stamp is None else max(current_stamp, refreshed_at)
    )
    write = (
        sa.update(ModelEndpoint)
        .where(
            ModelEndpoint.endpoint_id == endpoint.endpoint_id,
            ModelEndpoint.studio_loaded_facts_version == current_version,
        )
        .values(studio_lane_refreshed_at=latest_stamp)
    )
    if current_version == version:
        models = (
            await session.scalars(
                sa.select(EndpointModel)
                .where(EndpointModel.endpoint_id == endpoint.endpoint_id)
                .execution_options(populate_existing=True)
            )
        ).all()
        changed = _apply_lane_status(models, live) if live is not None else False
        write = write.values(studio_loaded_facts_version=version + int(changed))
    await session.execute(write.execution_options(synchronize_session="fetch"))


def _apply_lane_status(models: Collection[EndpointModel], live: StudioStatus) -> bool:
    """Merge a fenced status and report whether its loaded flags changed."""
    changed = False
    for model in models:
        loaded_changed = model.apply_studio_lane_status(live)
        changed = changed or loaded_changed
    return changed


def _auto_load_options(model: EndpointModel) -> StudioLoadOptions:
    """Use the saved request, otherwise the observed form prefill."""
    if model.requested_load_options:
        return saved_load_options(model.requested_load_options)
    context_length = model.context_length or model.training_context_length or 4096
    return StudioLoadOptions(
        context_length=context_length,
        lanes=model.parallel_slots or 1,
        gguf_variant=model.effective_quantization,
        settings=model.load_settings,
    )


def _saved_settings_refusal(model: EndpointModel) -> str | None:
    """A loaded Studio model must serve the owner's saved configuration."""
    # Review (Codex, PR 766, verify saved settings against live status): the stored
    # facts the throttled refresh keeps current are enough by the principal's call; a
    # change made in Studio's own screen inside the refresh window is an accepted edge.
    if model.requested_load_options is None:
        return None
    try:
        verify_loaded_settings(
            model.model_id,
            saved_load_options(model.requested_load_options),
            StudioStatus(
                active_model=model.model_id,
                context_length=model.context_length,
                native_context_length=model.training_context_length,
                parallel_slots=model.parallel_slots,
                gguf_variant=model.effective_quantization,
            ),
        )
    except StudioControlError as exc:
        return str(exc)
    return None


async def _load_endpoint_for_load(
    session: AsyncSession, endpoint_id: UUID
) -> ModelEndpoint | None:
    return await session.scalar(
        sa.select(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint_id)
        .options(selectinload(ModelEndpoint.slot), selectinload(ModelEndpoint.models))
    )


async def _alias_loaded_now(
    session: AsyncSession, endpoint_id: UUID, gateway_alias: str
) -> bool:
    row = await session.execute(
        sa.select(EndpointModel.loaded, EndpointModel.parallel_slots).where(
            EndpointModel.endpoint_id == endpoint_id,
            EndpointModel.gateway_alias == gateway_alias,
            EndpointModel.disappeared_at.is_(None),
        )
    )
    return any(loaded and slots for loaded, slots in row.all())


async def _frozen_route_refusal(session: AsyncSession, job_id: UUID) -> str | None:
    """The retry path's frozen-route check (440) for any Studio-routed candidate,
    with the worker's own live status refresh standing in for probe freshness."""
    row = (
        await session.execute(
            sa.select(
                JobSubmission.submitted_by,
                JobGatewayRoute.entry_model,
                JobGatewayRoute.judge_model,
                JobGatewayRoute.model_quantization,
                JobGatewayRoute.judge_model_quantization,
                JobGatewayRoute.protocol,
                JobGatewayRoute.model_context_length,
                JobGatewayRoute.judge_model_context_length,
                *load_setting_columns(JobGatewayRoute, "model_load_"),
                *sampling_columns(JobGatewayRoute, "model_sampling_"),
                *sampling_columns(JobGatewayRoute, "judge_model_sampling_"),
            )
            .join(JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id)
            .where(JobSubmission.job_id == job_id)
        )
    ).one_or_none()
    if row is None:
        return await _frozen_seats_refusal(session, job_id)
    submitted_by, model, judge_model, quantization, judge_quantization, protocol = row[
        :6
    ]
    context_length = row[6]
    load_settings = row[8 : 8 + len(LOAD_SETTINGS)]
    # The model's sampling columns, then the judge's, each in registry order.
    sampling = row[8 + len(LOAD_SETTINGS) :]
    return await self_hosted_route_refusal(
        session,
        user_id=submitted_by or "",
        model=model,
        judge_model=judge_model,
        model_quantization=quantization,
        judge_model_quantization=judge_quantization,
        model_sampling=sampling_from(sampling[: len(sampling) // 2]),
        judge_model_sampling=sampling_from(sampling[len(sampling) // 2 :]),
        model_context_length=context_length,
        judge_model_context_length=row[7],
        model_load_settings=load_settings_from(load_settings),
        protocol=protocol,
        require_snapshot_match=True,
        require_live=False,
    )


async def _frozen_seats_refusal(session: AsyncSession, job_id: UUID) -> str | None:
    """The same check for a team, which has no job route: each seat's binding holds
    what its self-hosted model was."""
    user_id = await session.scalar(
        sa.select(JobSubmission.submitted_by).where(JobSubmission.job_id == job_id)
    )
    for binding in await session.scalars(
        sa.select(JobSeatCredential.binding)
        .where(JobSeatCredential.job_id == job_id)
        .order_by(JobSeatCredential.seat_name)
    ):
        refusal = await self_hosted_seat_refusal(
            session, binding, user_id=user_id or "", require_live=False
        )
        if refusal is not None:
            return refusal
    return None


async def _record_held_speed_settings(session: AsyncSession, job_id: UUID) -> None:
    """Stamp an admitted route with the speed-only settings and lanes its model holds
    now: the run starts on those, whatever the model held when it was queued."""
    route = await session.get(JobGatewayRoute, job_id)
    job = await session.get(JobSubmission, job_id)
    if route is None or job is None:
        return
    # The submitter's own model, read as the frozen-route check reads it.
    facts = await owned_alias_facts(
        session,
        user_id=job.submitted_by or "",
        aliases=[route.entry_model],
        require_live=False,
    )
    held = facts.get(route.entry_model)
    if held is None:
        return
    speed = {
        setting.name: held.load_settings[setting.name]
        for setting in LOAD_SETTINGS
        if not setting.configuration and setting.name in held.load_settings
    }
    route.model_load_settings = {
        **configuration_settings(route.model_load_settings),
        **speed,
    }
    route.model_parallel_slots = held.parallel_slots
    await session.flush()


async def _studio_load_outcome(
    session: AsyncSession,
    *,
    endpoint_id: UUID,
    gateway_alias: str,
    model_name: str,
    label: str,
    endpoint_in_use: bool,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    proxy: LiteLlmProxyClient | None,
    sessionmaker: async_sessionmaker[AsyncSession],
    jobs: dict[UUID, asyncio.Task[None]],
) -> _LoadOutcome:
    """Start or join one load per endpoint for an unloaded target (423); an
    endpoint serving a running or admitted job is never evicted."""
    endpoint = await _load_endpoint_for_load(session, endpoint_id)
    if endpoint is None:
        return _LoadOutcome(f"model not loaded on {label}")
    job = await read_load_job(session, endpoint)
    if job is not None and job.interrupted:
        job = None
    if job is not None and job.gateway_alias == gateway_alias:
        if job.state == "loading":
            return _LoadOutcome(f"loading {model_name} on {label}")
        if (
            job.state == "failed"
            and job.started_by_worker
            and job.failure_consumed_by_job_id is None
        ):
            reason = job.error or "the load failed"
            return _LoadOutcome(
                f"loading {model_name} on {label} failed: {reason}",
                failed=True,
                job=job,
            )
        # A fresh resident check may have landed after the candidate read;
        # admit it on the next tick instead of starting another load.
        if await _alias_loaded_now(session, endpoint_id, gateway_alias):
            return _LoadOutcome(f"loading {model_name} on {label}")
    if job is not None and job.state == "loading":
        # A different alias is mid-load on this box: one load at a time.
        return _LoadOutcome(f"waiting for the load on {label} to finish")
    if endpoint_in_use:
        # Loading now would evict a running or admitted job's model.
        return _LoadOutcome(
            f"waiting for {label}'s current model to finish before loading {model_name}"
        )
    model = next(
        (
            row
            for row in (endpoint.models if endpoint else ())
            if row.gateway_alias == gateway_alias and row.disappeared_at is None
        ),
        None,
    )
    if endpoint is None or model is None:
        # The row the candidate read saw is gone; the next tick settles it.
        return _LoadOutcome(f"model not loaded on {label}")
    try:
        started = await begin_load(
            session,
            store,
            settings,
            resolver,
            transport,
            proxy,
            endpoint,
            gateway_alias,
            _auto_load_options(model),
            remember=False,
            started_by_worker=True,
            jobs=jobs,
            sessionmaker=sessionmaker,
        )
    except (EndpointNotFound, EndpointRefused) as exc:
        # A concurrent manual Load claimed it first; join it next tick.
        logger.info("could not start loading %s on %s: %s", model_name, label, exc)
        return _LoadOutcome(f"model not loaded on {label}")
    return _LoadOutcome(f"loading {model_name} on {label}", job=started)


async def studio_admission_for_tick(
    session: AsyncSession,
    *,
    store: SecretStore | None = None,
    settings: Settings | None = None,
    resolver: Resolver | None = None,
    transport: EndpointTransport | None = None,
    # Loop time ending the live refresh, so a tick's passes share one window.
    refresh_deadline: float | None = None,
    refresh_lane_facts: bool = True,
    proxy: LiteLlmProxyClient | None = None,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
    load_jobs: dict[UUID, asyncio.Task[None]] | None = None,
    claim_kinds: Collection[str] | None = None,
    claim_environments: Collection[str] | None = None,
    skip_job_ids: Collection[UUID] | None = None,
    deployment: str | None = None,
    candidate_job_ids: Collection[UUID] | None = None,
) -> StudioTickAdmission:
    """Blocked jobs and lane reservations, read fresh every call so a reload
    or an unload is live on the very next tick -- nothing here is cached.

    Candidates are walked oldest-first, charging each admission against the
    same endpoints before the next candidate is judged -- two PENDING jobs on
    a one-lane endpoint in the same call admit exactly one, not both.

    `store`/`settings` opt into the live refresh above (finding 1); omitted,
    admission reads only stored `endpoint_models` facts, as before.

    `sessionmaker`/`load_jobs` opt an unloaded Studio target into loading
    itself (423), only for the `claim_kinds` and `claim_environments` this
    worker claims; llama.cpp only waits.

    `skip_job_ids` leaves a job out entirely, charging no lane for it, so a
    caller that blocks it for another reason frees its capacity (433).
    """
    if refresh_lane_facts and store is not None and settings is not None:
        await _refresh_lane_facts(
            session,
            await _candidate_endpoint_ids(session, deployment),
            store=store,
            settings=settings,
            resolver=resolver,
            transport=transport,
            refresh_deadline=refresh_deadline,
        )
    load_triggering = (
        store is not None
        and settings is not None
        and sessionmaker is not None
        and load_jobs is not None
    )
    # Non-Optional locals: mypy cannot carry `load_triggering` into the loop.
    load_store: SecretStore | None = store
    load_settings: Settings | None = settings
    load_sessionmaker: async_sessionmaker[AsyncSession] | None = sessionmaker
    load_jobs_map: dict[UUID, asyncio.Task[None]] | None = load_jobs
    if load_triggering:
        assert load_store is not None
        assert load_settings is not None
        assert load_sessionmaker is not None
        assert load_jobs_map is not None
    runner_cap = settings.runner.n_concurrent_trials if settings is not None else None
    applying = set(
        await session.scalars(
            sa.select(ModelEndpoint.endpoint_id).where(
                ModelEndpoint.studio_load_expires_at > datetime.now(UTC)
            )
        )
    )
    used = await _used_lanes_by_endpoint(session)
    candidate_rows = list(
        (
            await session.execute(
                sa.select(
                    JobSubmission.job_id,
                    JobSubmission.harbor_job_config,
                    JobSubmission.kind,
                    EndpointModel.endpoint_id,
                    EndpointModel.parallel_slots,
                    EndpointModel.loaded,
                    EndpointModel.gateway_alias,
                    EndpointModel.display_name,
                    ModelEndpoint.label,
                    ModelEndpoint.server_kind,
                    EndpointModel,
                    JOB_MODELS.c.seat,
                )
                .select_from(JobSubmission)
                .join(JOB_MODELS, sa.true())
                .join(EndpointModel, JOB_MODEL_SERVED)
                .join(
                    ModelEndpoint,
                    ModelEndpoint.endpoint_id == EndpointModel.endpoint_id,
                )
                .where(
                    *claim_readiness_conditions(datetime.now(UTC), deployment),
                    ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
                    *(
                        [job_id_filter(candidate_job_ids)]
                        if candidate_job_ids is not None
                        else []
                    ),
                    *(
                        [JobSubmission.environment.in_(list(claim_environments))]
                        if claim_environments is not None
                        else []
                    ),
                    *(
                        [job_id_filter(skip_job_ids, exclude=True)]
                        if skip_job_ids
                        else []
                    ),
                )
                .order_by(
                    JobSubmission.available_at,
                    JobSubmission.submitted_at,
                    JobSubmission.job_id,
                )
            )
        ).tuples()
    )

    endpoint_ids = {row[3] for row in candidate_rows}
    stored_jobs: dict[UUID, StudioLoadJob] = {}
    if endpoint_ids:
        rows = await session.execute(
            sa.select(StudioLoadJobRow, ModelEndpoint.studio_load_expires_at)
            .join(
                ModelEndpoint, ModelEndpoint.endpoint_id == StudioLoadJobRow.endpoint_id
            )
            .where(StudioLoadJobRow.endpoint_id == sa.any_(uuid_array(endpoint_ids)))
            .execution_options(populate_existing=True)
        )
        for row, lease in rows:
            snapshot = load_job_snapshot(row, lease)
            if snapshot is not None:
                stored_jobs[row.endpoint_id] = snapshot

    by_job: dict[UUID, list[tuple]] = defaultdict(list)
    configs: dict[UUID, dict] = {}
    job_kinds: dict[UUID, str] = {}
    #: A team's agents on each model; empty for every other job.
    teams: dict[UUID, Counter[SeatModel]] = defaultdict(Counter)
    for row in candidate_rows:
        job_id, seat = row[0], row[-1]
        if row[3:-1] not in by_job[job_id]:
            by_job[job_id].append(row[3:-1])
        if seat:
            teams[job_id][row[3], row[6], row[4]] += 1
        configs.setdefault(job_id, row[1])
        job_kinds.setdefault(job_id, row[2])

    result = StudioTickAdmission()
    reserved_this_call: dict[UUID, int] = defaultdict(int)
    claimed_failures: set[UUID] = set()
    for job_id, endpoints in by_job.items():
        # `parallel_slots` alone is stale after an unload or a model switch
        # (refresh_endpoint's merge carries it forward); `loaded` is not.
        remaining: int | None = None
        wait_reason: str | None = None
        load_failure: tuple[str, bool] | None = None
        needs = _team_lanes(teams.get(job_id, {}))
        short: set[UUID] = set()
        room: dict[UUID, int] = {}
        job_loads = load_triggering and (
            claim_kinds is None or job_kinds[job_id] in claim_kinds
        )
        studio_aliases: dict[UUID, set[str]] = defaultdict(set)
        for (
            endpoint_id,
            _slots,
            _loaded,
            alias,
            _name,
            _label,
            kind,
            _model,
        ) in endpoints:
            if kind is ServerKind.UNSLOTH_STUDIO:
                studio_aliases[endpoint_id].add(alias)
        two_models = next(
            (row[5] for row in endpoints if len(studio_aliases.get(row[0], ())) > 1),
            None,
        )
        if job_loads and two_models is not None:
            # Studio serves one model at a time: loading either evicts the other.
            result.load_failures[job_id] = (
                f"this run needs two models loaded on {two_models} at once",
                False,
            )
            continue
        for (
            endpoint_id,
            parallel_slots,
            loaded,
            gateway_alias,
            display_name,
            label,
            server_kind,
            model,
        ) in endpoints:
            in_flight = stored_jobs.get(endpoint_id)
            if (
                job_loads
                and in_flight is not None
                and in_flight.gateway_alias == gateway_alias
                and in_flight.state == "failed"
                and not in_flight.interrupted
                and in_flight.started_by_worker
                and in_flight.failure_consumed_by_job_id is None
            ):
                if endpoint_id in claimed_failures:
                    wait_reason = f"waiting for the load on {label} to finish"
                    remaining = None
                    break
                claimed_failures.add(endpoint_id)
                result.failure_claims[job_id] = (
                    endpoint_id,
                    in_flight.load_request_id,
                )
                load_failure = (
                    f"loading {display_name} on {label} failed: "
                    f"{in_flight.error or 'the load failed'}",
                    True,
                )
                break
            if endpoint_id in applying and (
                in_flight is None or in_flight.state != "loading"
            ):
                wait_reason = f"waiting for the load on {label} to finish"
                remaining = None
                break
            if (
                loaded
                and parallel_slots
                and in_flight is not None
                and in_flight.state == "loading"
            ):
                # Any unfinished load may change context or lanes before verification.
                wait_reason = f"waiting for the load on {label} to finish"
                remaining = None
                break
            if loaded and server_kind is ServerKind.UNSLOTH_STUDIO:
                refusal = _saved_settings_refusal(model)
                if refusal is not None:
                    load_failure = (refusal, False)
                    break
            if not (loaded and parallel_slots):
                if job_loads and server_kind is ServerKind.UNSLOTH_STUDIO:
                    if endpoint_id in claimed_failures:
                        wait_reason = f"waiting for the load on {label} to finish"
                        remaining = None
                        break
                    endpoint_in_use = (
                        used.get(endpoint_id, 0) + reserved_this_call[endpoint_id] > 0
                    )
                    assert load_store is not None
                    assert load_settings is not None
                    assert load_sessionmaker is not None
                    assert load_jobs_map is not None
                    outcome = await _studio_load_outcome(
                        session,
                        endpoint_id=endpoint_id,
                        gateway_alias=gateway_alias,
                        model_name=display_name,
                        label=label,
                        endpoint_in_use=endpoint_in_use,
                        store=load_store,
                        settings=load_settings,
                        resolver=resolver,
                        transport=transport,
                        proxy=proxy,
                        sessionmaker=load_sessionmaker,
                        jobs=load_jobs_map,
                    )
                    if outcome.job is not None:
                        stored_jobs[endpoint_id] = outcome.job
                    if outcome.failed:
                        assert outcome.job is not None
                        if endpoint_id in claimed_failures:
                            wait_reason = f"waiting for the load on {label} to finish"
                        else:
                            claimed_failures.add(endpoint_id)
                            result.failure_claims[job_id] = (
                                endpoint_id,
                                outcome.job.load_request_id,
                            )
                            load_failure = (outcome.reason, outcome.retryable)
                    else:
                        wait_reason = outcome.reason
                else:
                    wait_reason = f"model not loaded on {label}"
                remaining = None
                break
            free = (
                parallel_slots
                - used.get(endpoint_id, 0)
                - reserved_this_call[endpoint_id]
            )
            wanted = "a lane"
            if endpoint_id in needs:
                # Its agents on the server's other models count too, up to all lanes.
                need = min(needs[endpoint_id], parallel_slots)
                room[endpoint_id] = max(room.get(endpoint_id, 0), free)
                if free < need:
                    # A team cannot start on fewer lanes, as other jobs can.
                    wanted = f"{need} lanes"
                    short.add(endpoint_id)
                    free = 0
            remaining = free if remaining is None else min(remaining, free)
            if free <= 0:
                wait_reason = f"waiting for {wanted} on {label}"
        if load_failure is not None:
            result.load_failures[job_id] = load_failure
            continue
        if remaining is None or remaining <= 0:
            result.blocked_job_ids.append(job_id)
            result.wait_reasons[job_id] = wait_reason or "waiting for a lane"
            if remaining is not None:
                # Only where it is short of lanes: newer jobs leave these to the team,
                # or a stream of one-lane jobs could keep it waiting.
                for endpoint_id in short:
                    reserved_this_call[endpoint_id] += room[endpoint_id]
            continue
        if job_loads and studio_aliases:
            # Durable facts decide, not this process's load registry: a restarted
            # or sibling worker must refuse the same drift (PR 479 review).
            refusal = await _frozen_route_refusal(session, job_id)
            if refusal is not None:
                result.load_failures[job_id] = (refusal, False)
                continue
        if endpoints:
            await _record_held_speed_settings(session, job_id)
        config = configs[job_id]
        trial_count = _trial_count(config)
        requested = config.get(LANE_RESERVATION_KEY) or trial_count
        reservation = min(requested, trial_count, remaining)
        if runner_cap:
            reservation = min(reservation, runner_cap)
        result.reservations[job_id] = reservation
        for endpoint_id, lanes in needs.items():
            reserved_this_call[endpoint_id] += lanes
        for endpoint_id, *_rest in endpoints:
            if endpoint_id not in needs:
                reserved_this_call[endpoint_id] += reservation
    return result


def reserve_lanes(job: JobSubmission, reservation: int) -> None:
    """Stamp the claimed job's admitted lane count -- reassigns the dict
    (not an in-place mutation) so JSONB change tracking sees it."""
    job.harbor_job_config = {
        **job.harbor_job_config,
        LANE_RESERVATION_KEY: reservation,
    }
