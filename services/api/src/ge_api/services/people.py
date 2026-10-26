"""What People shows the owner: every account, and whether deletions still sync."""

from __future__ import annotations

from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.identity import Identity, IdentityEventCursor, User
from ge_api.schemas import DeletionSyncRead, PersonRead
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import IdentitySettings

#: Missed reconcile runs before People calls the deletion sync stale.
STALE_AFTER_INTERVALS = 3

#: The `PersonRead` fields read straight off the `users` row.
_USER_FIELDS = tuple(name for name in PersonRead.model_fields if name != "has_identity")


async def list_people(
    session: AsyncSession, user_id: str | None = None
) -> list[PersonRead]:
    """Every account oldest first, or the one `user_id` names, as People shows it."""
    query = sa.select(
        User, sa.exists().where(Identity.user_id == User.user_id)
    ).order_by(User.created_at, User.user_id)
    if user_id is not None:
        query = query.where(User.user_id == user_id)
    rows = await session.execute(query)
    return [
        PersonRead.model_validate(
            {
                **{name: getattr(user, name) for name in _USER_FIELDS},
                "has_identity": has_identity,
            }
        )
        for user, has_identity in rows
    ]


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
