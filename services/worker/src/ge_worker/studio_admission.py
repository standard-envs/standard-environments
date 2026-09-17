"""Per-Studio-endpoint lane admission (ticket 415 layer 3): cap concurrent
trials at the loaded model's probed `parallel_slots`; queue the rest."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_api.services.endpoints import Resolver, _probe_target
from ge_core.adapters.self_hosted_probe import EndpointTransport, HttpxEndpointTransport
from ge_core.adapters.studio_control import status as fetch_status
from ge_core.config import Settings
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.models.self_hosted import ServerKind
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_worker.store import claim_readiness_conditions

logger = logging.getLogger(__name__)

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
    """One tick's snapshot: PENDING jobs that must wait, and the
    `n_concurrent_trials` reservation for one that may claim."""

    blocked_job_ids: list[UUID] = field(default_factory=list)
    reservations: dict[UUID, int] = field(default_factory=dict)
    wait_reasons: dict[UUID, str] = field(default_factory=dict)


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


async def studio_admission_for_tick(
    session: AsyncSession,
    *,
    store: SecretStore | None = None,
    settings: Settings | None = None,
    resolver: Resolver | None = None,
    transport: EndpointTransport | None = None,
    refresh_cache: dict[UUID, float] | None = None,
    skip_job_ids: Collection[UUID] | None = None,
) -> StudioTickAdmission:
    """Blocked jobs and lane reservations, read fresh every call so a reload
    or an unload is live on the very next tick -- nothing here is cached.

    Candidates are walked oldest-first, charging each admission against the
    same endpoints before the next candidate is judged -- two PENDING jobs on
    a one-lane endpoint in the same call admit exactly one, not both.

    `store`/`settings` opt into the live refresh above (finding 1); omitted,
    admission reads only stored `endpoint_models` facts, as before.

    `skip_job_ids` leaves a job out entirely, charging no lane for it, so a
    caller that blocks it for another reason frees its capacity (433).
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
                ModelEndpoint.label,
            )
            .select_from(JobSubmission)
            .join(JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id)
            .join(EndpointModel, _ALIAS_MATCH)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .where(
                *claim_readiness_conditions(datetime.now(UTC)),
                ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
                *(
                    [JobSubmission.job_id.notin_(list(skip_job_ids))]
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

    by_job: dict[UUID, list[tuple]] = defaultdict(list)
    configs: dict[UUID, dict] = {}
    for job_id, config, endpoint_id, parallel_slots, loaded, label in candidate_rows:
        by_job[job_id].append((endpoint_id, parallel_slots, loaded, label))
        configs.setdefault(job_id, config)

    result = StudioTickAdmission()
    reserved_this_call: dict[UUID, int] = defaultdict(int)
    for job_id, endpoints in by_job.items():
        # `parallel_slots` alone is stale after an unload or a model switch
        # (refresh_endpoint's merge carries it forward); `loaded` is not.
        remaining: int | None = None
        wait_reason: str | None = None
        for endpoint_id, parallel_slots, loaded, label in endpoints:
            if not (loaded and parallel_slots):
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
