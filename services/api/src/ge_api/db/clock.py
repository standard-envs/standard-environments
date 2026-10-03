"""The database clock, shared by writers whose hosts' clocks disagree."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["database_now"]


async def database_now(session: AsyncSession) -> datetime:
    """`clock_timestamp()` from the database, so the VM and every laptop agree."""
    return (await session.execute(sa.select(sa.func.clock_timestamp()))).scalar_one()
