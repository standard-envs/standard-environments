"""Expire stored WorkOS pending invitations at their recorded deadlines."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables.identity import PeopleDirectoryState, PeopleInvitation
from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.worker_wakes import QUEUE_CHANNEL, wait_for_change, worker_wakes

logger = logging.getLogger(__name__)

INVITATION_EXPIRY_SUBJECT = "queue:invitation-expiry"
#: The one `people_directory_state` row the owner's replica reads.
DIRECTORY_STATE_ID = "directory"


async def notify_invitation_expiry(session: AsyncSession) -> None:
    """Queue a private worker wake in the current transaction; fires on commit."""
    await session.execute(
        sa.select(sa.func.pg_notify(QUEUE_CHANNEL, INVITATION_EXPIRY_SUBJECT))
    )


async def expire_due_invitations(session: AsyncSession, *, now: datetime) -> int:
    """Delete stored pending invitations past `expires_at` without moving epoch."""
    await session.get(
        PeopleDirectoryState,
        DIRECTORY_STATE_ID,
        populate_existing=True,
        with_for_update=True,
    )
    removed = await session.execute(
        sa.delete(PeopleInvitation).where(PeopleInvitation.expires_at <= now)
    )
    return int(getattr(removed, "rowcount", 0) or 0)


async def _next_delay(session: AsyncSession) -> float | None:
    """Seconds until the earliest pending invitation expires, or None when empty."""
    delay = await session.scalar(
        sa.select(
            sa.func.extract(
                "epoch",
                sa.func.min(PeopleInvitation.expires_at) - sa.func.clock_timestamp(),
            )
        )
    )
    return None if delay is None else max(0.0, float(delay))


async def invitation_expiries(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Wait on committed invitation writes or the nearest stored expiry deadline."""
    backoff = FIRST_BACKOFF_SECONDS
    with worker_wakes.subscription([INVITATION_EXPIRY_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    async with factory() as session:
                        await expire_due_invitations(
                            session, now=await database_now(session)
                        )
                        await session.commit()
                        delay = await _next_delay(session)
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- expired row stays for retry
                    logger.exception("invitation expiry pass failed")
                    await rest(stop, backoff)
                    backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                    continue
            await wait_for_change(changed, stop, delay)


__all__ = [
    "DIRECTORY_STATE_ID",
    "INVITATION_EXPIRY_SUBJECT",
    "expire_due_invitations",
    "invitation_expiries",
    "notify_invitation_expiry",
]
