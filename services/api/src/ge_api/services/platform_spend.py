"""Owner-only platform model spend, with a local dev-header fixture exemption."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobGatewayRoute, RunGroupJob
from ge_core.config import IdentityBackend, Settings
from ge_core.models.model_shapes import names_self_hosted_model
from ge_core.ports.identity import Principal

PLATFORM_SPEND_REFUSAL = (
    "the platform's model keys are the owner's; launch with your own provider "
    "credential"
)


def may_spend_platform(principal: Principal, settings: Settings) -> bool:
    """Require the owner for real identities, preserving local fixture spend."""
    return principal.is_owner or (
        settings.is_local_environment
        and settings.identity.backend is IdentityBackend.DEV_HEADER
    )


def platform_funded(funding_route: str, model: str, judge_model: str | None) -> bool:
    """A platform route spends the owner's key unless all its models are self-hosted."""
    if funding_route != "platform":
        return False
    return not all(
        names_self_hosted_model(name) for name in (model, judge_model) if name
    )


async def group_spends_platform(session: AsyncSession, group_id: UUID) -> bool:
    """Whether retrying any of the group's jobs would clone a platform-funded route."""
    routes = await session.execute(
        sa.select(
            JobGatewayRoute.funding_route,
            JobGatewayRoute.model,
            JobGatewayRoute.judge_model,
        )
        .join(RunGroupJob, RunGroupJob.job_id == JobGatewayRoute.job_id)
        .where(RunGroupJob.group_id == group_id)
    )
    return any(platform_funded(*route) for route in routes)
