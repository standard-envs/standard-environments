"""Per-Studio-endpoint lane admission (ticket 415 layer 3): cap concurrent
trials at the loaded model's probed `parallel_slots`; queue the rest."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_core.models.self_hosted import ServerKind
from ge_core.ports.runner import RunStatus

#: Server kinds whose probe reports a lane count; every other kind's
#: `parallel_slots` is always None and carries no ceiling.
LANE_BEARING_SERVER_KINDS = (ServerKind.UNSLOTH_STUDIO, ServerKind.LLAMACPP)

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


async def _used_lanes_by_endpoint(session: AsyncSession) -> dict[UUID, int]:
    """Lanes already reserved on RUNNING jobs, per endpoint they touch."""
    rows = (
        await session.execute(
            sa.select(
                EndpointModel.endpoint_id,
                sa.func.sum(
                    sa.func.coalesce(
                        JobSubmission.harbor_job_config[
                            "n_concurrent_trials"
                        ].astext.cast(sa.Integer),
                        0,
                    )
                ),
            )
            .select_from(JobSubmission)
            .join(JobGatewayRoute, JobGatewayRoute.job_id == JobSubmission.job_id)
            .join(EndpointModel, _ALIAS_MATCH)
            .join(ModelEndpoint, ModelEndpoint.endpoint_id == EndpointModel.endpoint_id)
            .where(
                JobSubmission.status == RunStatus.RUNNING,
                ModelEndpoint.server_kind.in_(LANE_BEARING_SERVER_KINDS),
            )
            .group_by(EndpointModel.endpoint_id)
        )
    ).tuples()
    return dict(rows.all())


async def studio_admission_for_tick(session: AsyncSession) -> StudioTickAdmission:
    """Blocked jobs and lane reservations, read fresh every call so a reload
    or an unload is live on the very next tick -- nothing here is cached.

    Candidates are walked oldest-first, charging each admission against the
    same endpoints before the next candidate is judged -- two PENDING jobs on
    a one-lane endpoint in the same call admit exactly one, not both.
    """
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
                JobSubmission.status == RunStatus.PENDING,
                JobSubmission.cancel_requested_at.is_(None),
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
        requested = config.get("n_concurrent_trials") or trial_count
        reservation = min(requested, trial_count, remaining)
        result.reservations[job_id] = reservation
        for endpoint_id, *_rest in endpoints:
            reserved_this_call[endpoint_id] += reservation
    return result


def reserve_lanes(job: JobSubmission, reservation: int) -> None:
    """Stamp the claimed job's admitted lane count -- reassigns the dict
    (not an in-place mutation) so JSONB change tracking sees it."""
    job.harbor_job_config = {
        **job.harbor_job_config,
        "n_concurrent_trials": reservation,
    }
