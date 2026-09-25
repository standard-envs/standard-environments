"""What People shows the owner: every account, and whether deletions still sync."""

from __future__ import annotations

from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import IdentityEventCursor, User
from ge_api.schemas import DeletionSyncRead, PersonRead
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import IdentitySettings

#: Missed reconcile runs before People calls the deletion sync stale.
STALE_AFTER_INTERVALS = 3


async def list_people(session: AsyncSession) -> list[PersonRead]:
    rows = await session.scalars(
        sa.select(User).order_by(User.created_at, User.user_id)
    )
    return [PersonRead.model_validate(row) for row in rows]


async def deletion_sync(
    session: AsyncSession,
    identity: IdentitySettings,
    interval_seconds: int,
    now: datetime,
) -> DeletionSyncRead | None:
    if not identity.workos_client_id:
        return None
    cursor = await session.get(IdentityEventCursor, workos_provider(identity))
    checked_at = cursor.checked_at if cursor else None
    stale = checked_at is None or now - checked_at > timedelta(
        seconds=interval_seconds * STALE_AFTER_INTERVALS
    )
    return DeletionSyncRead(
        checked_at=checked_at, interval_seconds=interval_seconds, stale=stale
    )
