"""Durable Search v2 input revisions and their PostgreSQL wake channels."""

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import SearchV2Revision

CONTENT_CHANGED_CHANNEL = "search_v2_content_changed"
ACCESS_CHANGED_CHANNEL = "search_v2_access_changed"


@dataclass(frozen=True, slots=True)
class SearchV2Revisions:
    """The catalog and permission revisions visible in one database snapshot."""

    content_generation: int
    access_generation: int


async def read_search_v2_revisions(session: AsyncSession) -> SearchV2Revisions:
    """Sum both counters in one read, returning zeros before the first write."""
    result = await session.execute(
        sa.select(
            sa.func.coalesce(sa.func.sum(SearchV2Revision.content_generation), 0),
            sa.func.coalesce(sa.func.sum(SearchV2Revision.access_generation), 0),
        )
    )
    content, access = result.one()
    return SearchV2Revisions(int(content), int(access))
