"""Relay port allocation -- the registry of who holds which port (ticket 144).

The range is configuration; the rows are derived from it on demand. One port
is held by at most one live endpoint, and allocation is a single locked read
of the lowest free row so concurrent registrations never share a port.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.endpoints import RelaySlot
from ge_core.models.self_hosted import PortRange

__all__ = ["RelayExhausted", "allocate_slot", "ensure_slots", "release_slot"]


class RelayExhausted(RuntimeError):
    """Every port in the configured range is held by a live endpoint."""


async def ensure_slots(session: AsyncSession, port_range: PortRange) -> int:
    """Insert any port of *port_range* not yet rowed. Returns rows added."""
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
    """Hold the lowest free port in *port_range* for *endpoint_id*."""
    await ensure_slots(session, port_range)
    port = await session.scalar(
        sa.select(RelaySlot.port)
        .where(
            RelaySlot.endpoint_id.is_(None),
            RelaySlot.port.between(port_range.first, port_range.last),
        )
        .order_by(RelaySlot.port)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if port is None:
        raise RelayExhausted("no free relay port in the configured range")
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
