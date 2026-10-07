"""Durable agent-route lineage used by evaluation configuration projection."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.sampling_columns import sampling_columns, sampling_from
from ge_api.db.tables import EndpointModel, JobGatewayRoute, JobSubmission, Trial
from ge_core.models.load_settings import LOAD_SETTINGS
from ge_core.models.model_shapes import self_hosted_canonical_model
from ge_core.models.sampling import SAMPLING_FIELDS

#: What a route froze for its model: the context window, each set sampling field
#: (the reasoning literal among them) and the load settings that define a round.
type ModelParameters = dict[str, float | int | str | list[str]]

_ROUND_SETTINGS = tuple(setting for setting in LOAD_SETTINGS if setting.configuration)
_PARAMETER_COLUMNS = (
    JobGatewayRoute.model_context_length,
    *sampling_columns(JobGatewayRoute, "model_sampling_"),
    *(getattr(JobGatewayRoute, f"model_load_{s.name}") for s in _ROUND_SETTINGS),
)


def _parameters(
    context_length: int | None, frozen: tuple[float | int | str | list[str] | None, ...]
) -> ModelParameters | None:
    """The set values as one mapping; None when the route froze none."""
    sampling, load = frozen[: len(SAMPLING_FIELDS)], frozen[len(SAMPLING_FIELDS) :]
    values: ModelParameters = dict(sampling_from(sampling) or {})  # type: ignore[arg-type]
    if context_length is not None:
        values["context_length"] = context_length
    for setting, value in zip(_ROUND_SETTINGS, load, strict=True):
        if value:
            values[setting.name] = value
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
    return None if row is None else _parameters(row[0], tuple(row[1:]))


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
            _parameters(context_length, tuple(sampling)),
        )
        for job_id, model_id, context_length, *sampling in rows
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
        parameters=_parameters(row[2], tuple(row[3:])),
    )
