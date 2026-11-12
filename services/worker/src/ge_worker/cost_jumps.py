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
#: Usage days judged, newest first; the export fills a day for about two more.
# Review finding (a late line moves the newest day past a jump): shown not to occur.
# Of $1,443 billed since 2026-10-01, $0.37 was exported 3 or more days after its usage
# day, bar one $8.70 month-level line (production, read 2026-11-12).
RECENT_DAYS = 3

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
    # Review finding (a later credit on a prior day reports an old jump again): the
    # largest negative line of 252,114 in production is half a cent, far under any
    # floor, so before and after agree (read 2026-11-12).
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
        newest = await session.scalar(
            sa.select(sa.func.max(ComputeBillLine.usage_date))
        )
        if newest is None:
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
            .where(
                ComputeBillLine.usage_date
                >= newest - timedelta(days=RECENT_DAYS - 1 + PRIOR_DAYS)
            )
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
        for day in (newest - timedelta(days=back) for back in range(RECENT_DAYS))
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


__all__ = ["PRIOR_DAYS", "RECENT_DAYS", "CostJump", "cost_jumps", "jump_report"]
