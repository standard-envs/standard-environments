"""The bill lines a billing pass made jump: a usage day at or above a floor and a
multiple of the line's own average over the seven days before."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import ComputeBillLine

#: The days before a usage day whose average it is compared with.
PRIOR_DAYS = 7
Line = tuple[str, str]


@dataclass(frozen=True, slots=True)
class CostJump:
    """One service and SKU's net cost on a usage day, beside its prior daily average."""

    usage_date: date
    service: str
    sku: str
    micros: int
    prior_micros: int


def _prior(days: dict[date, int], day: date) -> int:
    """The line's total over the `PRIOR_DAYS` days before *day*."""
    return sum(
        days.get(day - timedelta(days=back), 0) for back in range(1, PRIOR_DAYS + 1)
    )


def _jumped(
    days: dict[date, int], day: date, floor_micros: int, multiple: Decimal
) -> bool:
    """Whether *day* is at or above the floor and the multiple of its prior average."""
    # Review findings (a day can jump, stop and jump again as its prior week fills, or
    # two overlapping passes can both report): the cost is a second email. Replayed
    # over production's 35 passes of 2026-11-04 to 12, no day and line repeated; a
    # record of past reports would be a table kept for that email alone.
    total = days.get(day, 0)
    return total >= floor_micros and total * PRIOR_DAYS >= multiple * _prior(days, day)


async def cost_jumps(
    sessions: async_sessionmaker[AsyncSession],
    *,
    since: datetime | None,
    floor_micros: int,
    multiple: Decimal,
) -> list[CostJump]:
    """The jumps true now that were not true of the lines exported up to *since*,
    largest first; none when no bill was held before the pass."""
    if since is None:
        return []
    net = ComputeBillLine.cost_micros + ComputeBillLine.credits_micros
    async with sessions() as session:
        # Every usage day this pass imported a line for, so a pass catching up on
        # several days of export judges each of them.
        judged = sorted(
            await session.scalars(
                sa.select(ComputeBillLine.usage_date)
                .where(ComputeBillLine.exported_at > since)
                .distinct()
            )
        )
        if not judged:
            return []
        rows = await session.execute(
            sa.select(
                ComputeBillLine.usage_date,
                ComputeBillLine.service,
                ComputeBillLine.sku,
                sa.func.sum(net),
                sa.func.coalesce(
                    sa.func.sum(net).filter(ComputeBillLine.exported_at <= since), 0
                ),
            )
            .where(ComputeBillLine.usage_date >= judged[0] - timedelta(days=PRIOR_DAYS))
            .group_by(
                ComputeBillLine.usage_date, ComputeBillLine.service, ComputeBillLine.sku
            )
        )
        after: dict[Line, dict[date, int]] = {}
        before: dict[Line, dict[date, int]] = {}
        for day, service, sku, total, held in rows:
            after.setdefault((service, sku), {})[day] = int(total)
            before.setdefault((service, sku), {})[day] = int(held)
    jumps = [
        CostJump(day, service, sku, days[day], _prior(days, day) // PRIOR_DAYS)
        for (service, sku), days in after.items()
        for day in judged
        if _jumped(days, day, floor_micros, multiple)
        and not _jumped(before[service, sku], day, floor_micros, multiple)
    ]
    return sorted(jumps, key=lambda jump: (-jump.micros, jump.service, jump.sku))


def _usd(micros: int) -> str:
    """Micro-dollars as dollars and cents."""
    return f"${Decimal(micros) / 1_000_000:.2f}"


async def jump_report(
    sessions: async_sessionmaker[AsyncSession],
    *,
    since: datetime | None,
    floor_micros: int,
    multiple: Decimal,
) -> str | None:
    """The pass's jumps as the one log line the cost alert matches, or None for none."""
    jumps = await cost_jumps(
        sessions, since=since, floor_micros=floor_micros, multiple=multiple
    )
    if not jumps:
        return None
    items = "; ".join(
        f"{jump.usage_date} {jump.service} / {jump.sku} {_usd(jump.micros)}"
        f" ({PRIOR_DAYS}-day avg {_usd(jump.prior_micros)})"
        for jump in jumps
    )
    return f"cost lines jumped n={len(jumps)}: {items}"


__all__ = ["PRIOR_DAYS", "CostJump", "cost_jumps", "jump_report"]
