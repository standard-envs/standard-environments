"""Durable agent-route lineage used by evaluation configuration projection."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.sampling_columns import sampling_columns, sampling_from
from ge_api.db.tables import EndpointModel, JobGatewayRoute, JobSubmission, Trial
from ge_core.harbor.compaction import compaction_values
from ge_core.models.model_shapes import self_hosted_canonical_model

#: What a route froze for its model: the context window, the token count its
#: agents were told to compact at, and each set field, the reasoning literal among them.
type ModelParameters = dict[str, float | int | str]

_PARAMETER_COLUMNS = (
    JobGatewayRoute.model_context_length,
    JobGatewayRoute.compaction,
    *sampling_columns(JobGatewayRoute, "model_sampling_"),
)


def _parameters(
    context_length: int | None,
    compaction: bool,
    sampling: tuple[float | int | str | None, ...],
) -> ModelParameters | None:
    """The set values as one mapping; None when the route froze none. `compact_at`
    is present only when the route applied compaction."""
    values: ModelParameters = dict(sampling_from(sampling) or {})
    if context_length is not None:
        values["context_length"] = context_length
        if compaction:
            values["compact_at"] = compaction_values(context_length)["compact_at"]
    return values or None


async def route_model_parameters(
    session: AsyncSession, job_id: UUID
) -> ModelParameters | None:
    """The sampling and context window a job's route froze for its model."""
    row = (
        await session.execute(
            sa.select(*_PARAMETER_COLUMNS).where(JobGatewayRoute.job_id == job_id)
        )
    ).one_or_none()
    return None if row is None else _parameters(row[0], row[1], tuple(row[2:]))


async def self_hosted_route_facts(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, tuple[str | None, ModelParameters | None]]:
    """Per routed job: the run name of the endpoint model its entry serves (None off
    a self-hosted entry, or once that model is gone) and its frozen parameters."""
    if not job_ids:
        return {}
    rows = await session.execute(
        sa.select(JobGatewayRoute.job_id, EndpointModel.model_id, *_PARAMETER_COLUMNS)
        .outerjoin(
            EndpointModel,
            sa.or_(
                EndpointModel.gateway_alias == JobGatewayRoute.entry_model,
                EndpointModel.legacy_gateway_alias == JobGatewayRoute.entry_model,
            ),
        )
        .where(JobGatewayRoute.job_id.in_(job_ids))
    )
    return {
        job_id: (
            self_hosted_canonical_model(model_id) if model_id is not None else None,
            _parameters(context_length, bool(compaction), tuple(sampling)),
        )
        for job_id, model_id, context_length, compaction, *sampling in rows
    }


@dataclass(frozen=True, slots=True)
class SourceAgentQuantization:
    proven: bool
    value: str | None = None
    #: The source agent route's frozen model parameters, read with its quantization.
    parameters: ModelParameters | None = None


async def source_agent_quantization(
    session: AsyncSession,
    *,
    current_job_id: UUID,
    retry_of_trial_id: UUID,
    source_agent_job_id: UUID | None,
) -> SourceAgentQuantization:
    """Resolve the original agent route without trusting Trial.job_id on replay."""
    source_job_id = source_agent_job_id
    if source_job_id is None:
        source_job_id = await session.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == retry_of_trial_id)
        )
        if source_job_id == current_job_id:
            return SourceAgentQuantization(proven=False)
    if source_job_id is None:
        return SourceAgentQuantization(proven=False)
    row = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobGatewayRoute.model_quantization,
                *_PARAMETER_COLUMNS,
            )
            .outerjoin(
                JobGatewayRoute,
                JobGatewayRoute.job_id == JobSubmission.job_id,
            )
            .where(JobSubmission.job_id == source_job_id)
        )
    ).one_or_none()
    if row is None:
        return SourceAgentQuantization(proven=False)
    return SourceAgentQuantization(
        proven=True,
        value=row.model_quantization,
        parameters=_parameters(row[2], bool(row[3]), tuple(row[4:])),
    )
