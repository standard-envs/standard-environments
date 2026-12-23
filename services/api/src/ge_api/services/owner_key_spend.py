"""Owner-only spend on the owner's keys, with a local dev-header fixture exemption."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobGatewayRoute, RunGroupJob, RunGroupTeamTargetSeat
from ge_cli_core.models.model_shapes import (
    is_self_hosted_alias,
    is_self_hosted_model,
)
from ge_core.config import IdentityBackend, Settings
from ge_core.ports.identity import Principal

OWNER_KEYS_SPEND_REFUSAL = (
    "the model keys here are the owner's own; launch with your own provider credential"
)


def may_spend_owner_keys(principal: Principal, settings: Settings) -> bool:
    """Require the owner for real identities, preserving local fixture spend."""
    return principal.is_owner or (
        settings.is_local_environment
        and settings.identity.backend is IdentityBackend.DEV_HEADER
    )


def spends_owner_keys(is_byok: bool, entry: str, judge_model: str | None) -> bool:
    """A route spends the owner's key unless it is a caller's own or all self-hosted;
    `entry` is the route's gateway entry (`entry_model`), or a team seat's model."""
    if is_byok:
        return False
    return not all(
        is_self_hosted_alias(name) or is_self_hosted_model(name)
        for name in (entry, judge_model)
        if name
    )


async def group_spends_owner_keys(session: AsyncSession, group_id: UUID) -> bool:
    """Whether retrying a job of the group would clone a route on the owner's keys."""
    routes = await session.execute(
        sa.select(
            JobGatewayRoute.is_byok,
            JobGatewayRoute.entry_model,
            JobGatewayRoute.judge_model,
        )
        .join(RunGroupJob, RunGroupJob.job_id == JobGatewayRoute.job_id)
        .where(RunGroupJob.group_id == group_id)
    )
    if any(spends_owner_keys(*route) for route in routes):
        return True
    # A team job has no route of its own: its seats say which use the gateway.
    seats = await session.scalars(
        sa.select(RunGroupTeamTargetSeat.model).where(
            RunGroupTeamTargetSeat.group_id == group_id,
            RunGroupTeamTargetSeat.gateway.is_not(None),
            RunGroupTeamTargetSeat.credential_id.is_(None),
        )
    )
    return any(spends_owner_keys(False, model or "", None) for model in seats)
