"""The one conditional write behind every `last_used_at` column that requests touch."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

# Query Insights, 24 h to 15 Nov 2026 17:03 UTC: the credential stamp averaged 1.4 s,
# nearly all lock wait; a recent stamp skips the row lock, but a due one can still wait.
LAST_USED_WINDOW = timedelta(minutes=5)


async def stamp_last_used(
    session: AsyncSession,
    last_used_at: InstrumentedAttribute[datetime | None],
    key: sa.ColumnElement[bool],
    now: datetime,
) -> bool:
    """Set `last_used_at` to `now` on the row `key` picks if it is missing or past
    `LAST_USED_WINDOW`, in the UPDATE's WHERE; False when the row was skipped."""
    result = await session.execute(
        sa.update(last_used_at.class_)
        .where(
            key,
            sa.or_(
                last_used_at.is_(None),
                last_used_at < now - LAST_USED_WINDOW,
            ),
        )
        .values({last_used_at.key: now})
        .execution_options(synchronize_session=False)
    )
    return bool(cast(CursorResult[Any], result).rowcount)
