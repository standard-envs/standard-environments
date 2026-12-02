"""Durable requests to remove a person's stored gateway call records."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.gateway_routes import GatewayCallDeletion


async def request_call_deletion(
    session: AsyncSession, user_id: str, cutoff: datetime
) -> None:
    """Ask to remove records through the cutoff without undoing an account deletion."""
    statement = insert(GatewayCallDeletion).values(user_id=user_id, cutoff=cutoff)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[GatewayCallDeletion.user_id],
            set_={
                "cutoff": sa.func.greatest(GatewayCallDeletion.cutoff, cutoff),
                "pending": True,
            },
        )
    )
