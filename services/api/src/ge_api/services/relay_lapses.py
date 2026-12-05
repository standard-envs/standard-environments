"""Disconnect silent relay endpoints at their stored heartbeat deadlines."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables import ModelEndpoint
from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.relay_slots import RELAY_LIVE
from ge_api.services.worker_wakes import QUEUE_CHANNEL, wait_for_change, worker_wakes
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

logger = logging.getLogger(__name__)

RELAY_LAPSE_SUBJECT = "queue:relay-lapses"


async def notify_relay_lapses(session: AsyncSession) -> None:
    """Queue a private worker wake in the current transaction; fires only on commit."""
    await session.execute(
        sa.select(sa.func.pg_notify(QUEUE_CHANNEL, RELAY_LAPSE_SUBJECT))
    )


async def reconcile_relay_lapses(session: AsyncSession, *, now: datetime) -> int:
    """Store silent relay disconnects and let the status trigger notify their owners."""
    # Review finding (per-tick row cap) shown invalid: the deadline consumer runs one
    # pass at a time, and the cap rule requires a dated incident.
    # Locked in `endpoint_id` order, as a verdict rebuild share-locks the lapsed relays
    # it read, so the two queue instead of deadlocking (STA-391).
    silent = (
        sa.select(ModelEndpoint.endpoint_id)
        .where(
            ModelEndpoint.access == EndpointAccess.RELAY,
            ModelEndpoint.status == EndpointStatus.CONNECTED,
            ModelEndpoint.revoked_at.is_(None),
            # Review finding (null heartbeat fixture) shown invalid: writers that
            # connect a relay set a heartbeat or retain one they checked. A null
            # fixture would misrepresent those writes.
            sa.or_(
                ModelEndpoint.last_seen_at.is_(None),
                ModelEndpoint.last_seen_at < now - RELAY_LIVE,
            ),
        )
        .order_by(ModelEndpoint.endpoint_id)
        .with_for_update()
    )
    changed = await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id.in_(silent))
        .values(status=EndpointStatus.DISCONNECTED, relay_lapsed_at=now)
    )
    return int(getattr(changed, "rowcount", 0) or 0)


async def _next_delay(session: AsyncSession) -> float | None:
    """Seconds to the earliest connected relay's lapse deadline, or None if idle."""
    earliest, has_null, db_now = (
        await session.execute(
            sa.select(
                sa.func.min(ModelEndpoint.last_seen_at),
                sa.func.bool_or(ModelEndpoint.last_seen_at.is_(None)),
                sa.func.clock_timestamp(),
            ).where(
                ModelEndpoint.access == EndpointAccess.RELAY,
                ModelEndpoint.status == EndpointStatus.CONNECTED,
                ModelEndpoint.revoked_at.is_(None),
            )
        )
    ).one()
    if has_null:
        return 0.0
    if earliest is None:
        return None
    return max(0.0, (earliest + RELAY_LIVE - db_now).total_seconds())


async def relay_lapses(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Wait on committed relay-connect notices or the nearest lapse deadline."""
    backoff = FIRST_BACKOFF_SECONDS
    with worker_wakes.subscription([RELAY_LAPSE_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    async with factory() as session:
                        await reconcile_relay_lapses(
                            session, now=await database_now(session)
                        )
                        await session.commit()
                        delay = await _next_delay(session)
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- a failed deadline remains in the row
                    logger.exception("relay lapse pass failed")
                    await rest(stop, backoff)
                    backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                    continue
            await wait_for_change(changed, stop, delay)


__all__ = [
    "RELAY_LAPSE_SUBJECT",
    "notify_relay_lapses",
    "reconcile_relay_lapses",
    "relay_lapses",
]
