"""Per-Studio-endpoint lane admission (ticket 415 layer 3): cap concurrent
trials at the loaded model's probed `parallel_slots`; queue the rest."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_api.services.endpoints import (
    EndpointNotFound,
    EndpointRefused,
    Resolver,
    _probe_target,
)
from ge_api.services.studio_control import StudioLoadJob, begin_load, evict_job
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.self_hosted_probe import EndpointTransport, HttpxEndpointTransport
from ge_core.adapters.studio_control import StudioLoadOptions
from ge_core.adapters.studio_control import status as fetch_status
from ge_core.config import Settings
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.models.self_hosted import ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_worker.store import claim_readiness_conditions

logger = logging.getLogger(__name__)

#: A load stuck "loading" longer than this is treated as hung and fails the
#: job (addendum: Studio's own load timeout is the primary bound, set on the
#: HTTP client in `studio_control._load_transport`; this is the backstop).
STUDIO_LOAD_HOLD_TIMEOUT_SECONDS = 900.0

#: Server kinds whose probe reports a lane count; every other kind's
#: `parallel_slots` is always None and carries no ceiling.
LANE_BEARING_SERVER_KINDS = (ServerKind.UNSLOTH_STUDIO, ServerKind.LLAMACPP)

#: A live Studio status refresh is throttled to once per endpoint per this
#: many seconds (415 finding 1); the principal edits endpoints from Studio's
#: own UI, which never writes back to our database.
STUDIO_LANE_REFRESH_SECONDS = 30

#: A job's self-hosted aliases live on job_gateway_routes (model, judge_model);
#: either can name an endpoint this job's trials run against.
_ALIAS_MATCH = sa.or_(
    EndpointModel.gateway_alias == JobGatewayRoute.model,
    EndpointModel.gateway_alias == JobGatewayRoute.judge_model,
)


@dataclass(frozen=True)
class StudioTickAdmission:
    """One tick's snapshot: PENDING jobs that must wait, the
    `n_concurrent_trials` reservation for one that may claim, and jobs a
    Studio load has definitively doomed (423)."""

    blocked_job_ids: list[UUID] = field(default_factory=list)
    reservations: dict[UUID, int] = field(default_factory=dict)
    wait_reasons: dict[UUID, str] = field(default_factory=dict)
    #: job_id -> (error message, retryable). A failed or timed-out Studio
    #: load; the caller fails the job outright, it never reaches claim.
    load_failures: dict[UUID, tuple[str, bool]] = field(default_factory=dict)


@dataclass(frozen=True)
class _LoadOutcome:
    """What `_studio_load_outcome` decided for one (endpoint, model) pair a
    candidate job needs but is not currently loaded: either it keeps waiting
    (a load just started, is in flight, or is queued behind another one), or
    the load has failed/timed out and the job it is for must fail outright."""

    reason: str
    failed: bool = False
    retryable: bool = True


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
                JobSubmission.harbor_job_config,
                JobSubmission.terminal_status,
                JobSubmission.external_ref,
                EndpointModel.endpoint_id,
                EndpointModel.parallel_slots,
            )
            .select_from(JobSubmission)
            .join(JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id)
            .join(EndpointModel, _ALIAS_MATCH)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .where(
                JobSubmission.status == RunStatus.RUNNING,
                ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
            )
        )
    ).tuples()
    used: dict[UUID, int] = defaultdict(int)
    for config, terminal_status, external_ref, endpoint_id, parallel_slots in rows:
        if terminal_status is not None or _is_quota_waiting(external_ref):
            continue
        stamped = config.get(LANE_RESERVATION_KEY)
        if stamped is not None:
            used[endpoint_id] += int(stamped)
        else:
            used[endpoint_id] += _conservative_lanes(config, parallel_slots)
    return dict(used)


async def _candidate_endpoint_ids(session: AsyncSession) -> set[UUID]:
    rows = await session.execute(
        sa.select(EndpointModel.endpoint_id)
        .select_from(JobSubmission)
        .join(JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id)
        .join(EndpointModel, _ALIAS_MATCH)
        .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
        .where(
            *claim_readiness_conditions(datetime.now(UTC)),
            ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
        )
        .distinct()
    )
    return {row[0] for row in rows}


async def _refresh_lane_facts(
    session: AsyncSession,
    endpoint_ids: set[UUID],
    *,
    store: SecretStore,
    settings: Settings,
    resolver: Resolver | None,
    transport: EndpointTransport | None,
    refresh_cache: dict[UUID, float],
) -> None:
    """Best-effort live `/v1/status` refresh before judging candidates, so a
    model the principal unloaded from Studio's own UI is not admitted on
    stale `endpoint_models` facts (415 finding 1). Throttled per endpoint;
    an unreachable server keeps the stored facts and logs once.
    """
    now = datetime.now(UTC).timestamp()
    due = {
        endpoint_id
        for endpoint_id in endpoint_ids
        if now - refresh_cache.get(endpoint_id, -STUDIO_LANE_REFRESH_SECONDS)
        >= STUDIO_LANE_REFRESH_SECONDS
    }
    if not due:
        return
    endpoints = (
        await session.scalars(
            sa.select(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id.in_(due))
            .options(
                selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
            )
        )
    ).all()
    for endpoint in endpoints:
        refresh_cache[endpoint.endpoint_id] = now
        target = await _probe_target(endpoint, store, settings, resolver or Resolver())
        if isinstance(target, CatalogUnavailableReason):
            logger.warning(
                "Studio lane refresh unreachable for endpoint %s: %s",
                endpoint.endpoint_id,
                target.value,
            )
            continue
        try:
            live = await fetch_status(transport or HttpxEndpointTransport(), target)
        except Exception as exc:  # noqa: BLE001 -- best-effort, stored facts stand
            logger.warning(
                "Studio lane refresh failed for endpoint %s: %s",
                endpoint.endpoint_id,
                exc,
            )
            continue
        for model in endpoint.models:
            model.loaded = model.model_id == live.active_model
            if model.loaded:
                model.parallel_slots = live.parallel_slots
    await session.flush()


def _auto_load_options(model: EndpointModel) -> StudioLoadOptions:
    """The same prefill the launcher's manual Load form defaults to
    (`studio_control.load_options_for`), reshaped into a load request:
    admission has no user in the loop to ask for anything more specific."""
    context_length = model.context_length or model.training_context_length or 4096
    return StudioLoadOptions(
        context_length=context_length,
        lanes=model.parallel_slots or 1,
        gguf_variant=model.effective_quantization,
    )


async def _load_endpoint_for_load(
    session: AsyncSession, endpoint_id: UUID
) -> ModelEndpoint | None:
    return await session.scalar(
        sa.select(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint_id)
        .options(selectinload(ModelEndpoint.slot), selectinload(ModelEndpoint.models))
    )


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
    jobs: dict[UUID, StudioLoadJob],
) -> _LoadOutcome:
    """Ensures a load is under way for `gateway_alias` on `endpoint_id`, or
    reports why the candidate job must keep waiting or has failed outright
    (ticket 423). One load per endpoint at a time: a load already in flight
    for the same alias is joined, not restarted; one for a different alias
    holds this job until it finishes. A currently-in-use endpoint (a running
    or admitted job on it, any model) is never evicted to start a new load."""
    job = jobs.get(endpoint_id)
    if job is not None and job.gateway_alias == gateway_alias:
        if job.state == "loading":
            elapsed = (datetime.now(UTC) - job.started_at).total_seconds()
            if elapsed > STUDIO_LOAD_HOLD_TIMEOUT_SECONDS:
                evict_job(jobs, endpoint_id)
                return _LoadOutcome(
                    f"loading {model_name} on {label} did not finish within 15 minutes",
                    failed=True,
                )
            return _LoadOutcome(f"loading {model_name} on {label}")
        if job.state == "failed":
            reason = job.error or "the load failed"
            jobs.pop(endpoint_id, None)
            return _LoadOutcome(
                f"loading {model_name} on {label} failed: {reason}", failed=True
            )
        # job.state == "loaded", yet the candidate query that got us here
        # already saw this alias as *not* loaded in the DB: Studio unloaded
        # it again since (idle TTL, a restart, an outside actor -- addendum
        # finding 2) and this registry entry is stale. Forget it and fall
        # through to start a fresh load, same as no entry at all.
        jobs.pop(endpoint_id, None)
        job = None
    if job is not None and job.state == "loading":
        # A different alias is mid-load on this same box; only one load at a
        # time, so this job waits behind it rather than queuing a second one.
        return _LoadOutcome(f"waiting for the load on {label} to finish")
    if endpoint_in_use:
        # Starting a load now would evict whatever a running/admitted job on
        # this endpoint is using (addendum safety finding).
        return _LoadOutcome(
            f"waiting for {label}'s current model to finish before loading {model_name}"
        )
    endpoint = await _load_endpoint_for_load(session, endpoint_id)
    model = next(
        (
            row
            for row in (endpoint.models if endpoint else ())
            if row.gateway_alias == gateway_alias and row.disappeared_at is None
        ),
        None,
    )
    if endpoint is None or model is None:
        # The row this tick's candidate query saw is already gone; the next
        # tick's re-query settles it one way or the other.
        return _LoadOutcome(f"model not loaded on {label}")
    try:
        await begin_load(
            session,
            store,
            settings,
            resolver,
            transport,
            proxy,
            endpoint,
            gateway_alias,
            _auto_load_options(model),
            jobs=jobs,
            sessionmaker=sessionmaker,
        )
    except (EndpointNotFound, EndpointRefused) as exc:
        # A concurrent caller (the endpoint owner's own manual Load button,
        # racing this same tick) already claimed the load; join it next tick.
        logger.info("could not start loading %s on %s: %s", model_name, label, exc)
        return _LoadOutcome(f"model not loaded on {label}")
    return _LoadOutcome(f"loading {model_name} on {label}")


async def studio_admission_for_tick(
    session: AsyncSession,
    *,
    store: SecretStore | None = None,
    settings: Settings | None = None,
    resolver: Resolver | None = None,
    transport: EndpointTransport | None = None,
    refresh_cache: dict[UUID, float] | None = None,
    proxy: LiteLlmProxyClient | None = None,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
    load_jobs: dict[UUID, StudioLoadJob] | None = None,
) -> StudioTickAdmission:
    """Blocked jobs and lane reservations, read fresh every call so a reload
    or an unload is live on the very next tick -- nothing here is cached.

    Candidates are walked oldest-first, charging each admission against the
    same endpoints before the next candidate is judged -- two PENDING jobs on
    a one-lane endpoint in the same call admit exactly one, not both.

    `store`/`settings` opt into the live refresh above (finding 1); omitted,
    admission reads only stored `endpoint_models` facts, as before.

    `sessionmaker`/`load_jobs` (with `store`/`settings`) additionally opt an
    unloaded Studio target into loading itself (423) instead of only waiting;
    `load_jobs` is the caller's process-local load registry, read and written
    across ticks the same way `refresh_cache` is. Omitted, an unloaded target
    only ever waits, as before -- and a non-Studio lane-bearing kind (llama.cpp
    has no remote load API) always only waits.
    """
    if store is not None and settings is not None:
        await _refresh_lane_facts(
            session,
            await _candidate_endpoint_ids(session),
            store=store,
            settings=settings,
            resolver=resolver,
            transport=transport,
            refresh_cache=refresh_cache if refresh_cache is not None else {},
        )
    load_triggering = (
        store is not None
        and settings is not None
        and sessionmaker is not None
        and load_jobs is not None
    )
    # Rebound to non-Optional locals once, for the loop below -- mypy cannot
    # carry the `load_triggering` flag's proof across that much control flow.
    load_store: SecretStore | None = store
    load_settings: Settings | None = settings
    load_sessionmaker: async_sessionmaker[AsyncSession] | None = sessionmaker
    load_jobs_map: dict[UUID, StudioLoadJob] | None = load_jobs
    if load_triggering:
        assert load_store is not None
        assert load_settings is not None
        assert load_sessionmaker is not None
        assert load_jobs_map is not None
    runner_cap = settings.runner.n_concurrent_trials if settings is not None else None
    used = await _used_lanes_by_endpoint(session)
    candidate_rows = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.harbor_job_config,
                EndpointModel.endpoint_id,
                EndpointModel.parallel_slots,
                EndpointModel.loaded,
                EndpointModel.gateway_alias,
                EndpointModel.display_name,
                ModelEndpoint.label,
                ModelEndpoint.server_kind,
            )
            .select_from(JobSubmission)
            .join(JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id)
            .join(EndpointModel, _ALIAS_MATCH)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .where(
                *claim_readiness_conditions(datetime.now(UTC)),
                ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
            )
            .order_by(
                JobSubmission.available_at,
                JobSubmission.submitted_at,
                JobSubmission.job_id,
            )
        )
    ).tuples()

    by_job: dict[UUID, list[tuple]] = defaultdict(list)
    configs: dict[UUID, dict] = {}
    for row in candidate_rows:
        job_id = row[0]
        by_job[job_id].append(row[2:])
        configs.setdefault(job_id, row[1])

    result = StudioTickAdmission()
    reserved_this_call: dict[UUID, int] = defaultdict(int)
    for job_id, endpoints in by_job.items():
        # `parallel_slots` alone is stale after an unload or a model switch
        # (refresh_endpoint's merge carries it forward); `loaded` is not.
        remaining: int | None = None
        wait_reason: str | None = None
        load_failure: tuple[str, bool] | None = None
        for (
            endpoint_id,
            parallel_slots,
            loaded,
            gateway_alias,
            display_name,
            label,
            server_kind,
        ) in endpoints:
            if not (loaded and parallel_slots):
                if load_triggering and server_kind is ServerKind.UNSLOTH_STUDIO:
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
                    if outcome.failed:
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
            remaining = free if remaining is None else min(remaining, free)
            if remaining <= 0:
                wait_reason = f"waiting for a lane on {label}"
        if load_failure is not None:
            result.load_failures[job_id] = load_failure
            continue
        if remaining is None or remaining <= 0:
            result.blocked_job_ids.append(job_id)
            result.wait_reasons[job_id] = wait_reason or "waiting for a lane"
            continue
        config = configs[job_id]
        trial_count = _trial_count(config)
        requested = config.get(LANE_RESERVATION_KEY) or trial_count
        reservation = min(requested, trial_count, remaining)
        if runner_cap:
            reservation = min(reservation, runner_cap)
        result.reservations[job_id] = reservation
        for endpoint_id, *_rest in endpoints:
            reserved_this_call[endpoint_id] += reservation
    return result


def reserve_lanes(job: JobSubmission, reservation: int) -> None:
    """Stamp the claimed job's admitted lane count -- reassigns the dict
    (not an in-place mutation) so JSONB change tracking sees it."""
    job.harbor_job_config = {
        **job.harbor_job_config,
        LANE_RESERVATION_KEY: reservation,
    }
