"""Durable agent-route lineage used by evaluation configuration projection."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobGatewayRoute, JobSubmission, Trial


@dataclass(frozen=True, slots=True)
class SourceAgentQuantization:
    proven: bool
    value: str | None = None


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
            sa.select(JobSubmission.job_id, JobGatewayRoute.model_quantization)
            .outerjoin(
                JobGatewayRoute,
                JobGatewayRoute.job_id == JobSubmission.job_id,
            )
            .where(JobSubmission.job_id == source_job_id)
        )
    ).one_or_none()
    if row is None:
        return SourceAgentQuantization(proven=False)
    return SourceAgentQuantization(proven=True, value=row.model_quantization)
