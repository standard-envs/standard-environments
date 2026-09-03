"""Relay port allocation: one locked read of the lowest free row, so two
registrations never share a port (ticket 144)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.endpoints import RelaySlot
from ge_core.models.self_hosted import PortRange

__all__ = [
    "RELAY_LIVE",
    "RelayExhausted",
    "allocate_slot",
    "ensure_slots",
    "release_slot",
]

#: frpc heartbeats every 30s; after this long without one frps has dropped
#: the client and its proxy, so a released port is safe to hand out again.
RELAY_LIVE = timedelta(minutes=3)


class RelayExhausted(RuntimeError):
    """Every port in the configured range is held by a live endpoint."""


async def ensure_slots(session: AsyncSession, port_range: PortRange) -> int:
    """Insert any port of *port_range* not yet rowed. Returns rows added."""
    rowed = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RelaySlot)
        .where(RelaySlot.port.between(port_range.first, port_range.last))
    )
    if rowed == len(port_range):
        return 0
    statement = (
        insert(RelaySlot)
        .values([{"port": port} for port in port_range.ports()])
        .on_conflict_do_nothing(index_elements=[RelaySlot.port])
    )
    result = await session.execute(statement)
    return int(getattr(result, "rowcount", 0) or 0)


async def allocate_slot(
    session: AsyncSession, *, endpoint_id: UUID, port_range: PortRange
) -> int:
    """Hold the least recently released free port; a port released inside
    RELAY_LIVE is still cooling (its tunnel may not be torn down yet)."""
    await ensure_slots(session, port_range)
    cutoff = datetime.now(UTC) - RELAY_LIVE
    port = await session.scalar(
        sa.select(RelaySlot.port)
        .where(
            RelaySlot.endpoint_id.is_(None),
            RelaySlot.port.between(port_range.first, port_range.last),
            sa.or_(RelaySlot.released_at.is_(None), RelaySlot.released_at < cutoff),
        )
        .order_by(RelaySlot.released_at.asc().nulls_first(), RelaySlot.port)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if port is None:
        raise RelayExhausted(
            "no free relay port in the configured range (a port released in the "
            "last three minutes is still cooling down)"
        )
    await session.execute(
        sa.update(RelaySlot)
        .where(RelaySlot.port == port)
        .values(
            endpoint_id=endpoint_id, assigned_at=datetime.now(UTC), released_at=None
        )
    )
    return int(port)


async def release_slot(session: AsyncSession, *, endpoint_id: UUID) -> int | None:
    """Free the port held by *endpoint_id*; None when it held none."""
    port = await session.scalar(
        sa.update(RelaySlot)
        .where(RelaySlot.endpoint_id == endpoint_id)
        .values(endpoint_id=None, assigned_at=None, released_at=datetime.now(UTC))
        .returning(RelaySlot.port)
    )
    return int(port) if port is not None else None
