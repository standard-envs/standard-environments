"""The transaction locks every reader and writer of a sign-in identity takes."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import Identity, User


def _identity_lock(
    key: str | sa.ColumnElement[str], *, shared: bool
) -> sa.Function[Any]:
    """Derive the same transaction lock for both readers and writers of a key."""
    lock = (
        sa.func.pg_advisory_xact_lock_shared
        if shared
        else sa.func.pg_advisory_xact_lock
    )
    return lock(sa.func.hashtextextended(key, 0))


async def identity_lock(
    session: AsyncSession, key: str, *, shared: bool = False
) -> None:
    """Acquire one identity transaction lock."""
    await session.execute(sa.select(_identity_lock(key, shared=shared)))


async def lock_user_identities(session: AsyncSession, user_id: str) -> None:
    """Stabilize mappings, then lock each identity in provider and subject order."""
    await session.execute(
        sa.select(User.user_id)
        .where(User.user_id == user_id)
        .with_for_update(read=True, key_share=True)
    )
    # PostgreSQL locks after sorting. C matches the writers' Python string order.
    await session.execute(
        sa.select(
            _identity_lock(Identity.provider + "\n" + Identity.subject, shared=True)
        )
        .where(Identity.user_id == user_id)
        .order_by(Identity.provider.collate("C"), Identity.subject.collate("C"))
    )
