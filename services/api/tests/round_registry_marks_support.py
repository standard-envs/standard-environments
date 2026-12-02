"""The round registry sweeps only the datasets a change marked."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from dataset_reads_api_support import (
    two_publications,  # noqa: F401  (fixture)
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RoundRegistryMark,
)

FINISHED = datetime(2026, 9, 20, tzinfo=UTC)


async def _marked(session: AsyncSession) -> list[UUID]:
    """The datasets that hold a mark, in id order."""
    return list(
        await session.scalars(
            sa.select(RoundRegistryMark.dataset_id)
            .distinct()
            .order_by(RoundRegistryMark.dataset_id)
        )
    )
