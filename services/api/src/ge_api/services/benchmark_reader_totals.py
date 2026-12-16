"""A benchmark's totals as its ordinary readers read them, and the families where those
differ from the owner's stored rows (STA-878a, ADR-0056); nothing stores them yet."""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import text_array
from ge_api.db.tables import LeaderboardTaskTotals
from ge_api.services.analyze_stats import Family
from ge_api.services.leaderboard_groups import reader_group_scope
from ge_api.services.leaderboard_totals import (
    TOTALS_COLUMNS,
    family_key,
    scope_totals,
)

#: The `creator` of a benchmark's ordinary readers' rows; user ids are creators only
#: under `owner_kind = 'dataset'`, and the label grants no access (ADR-0056).
ORDINARY_AUDIENCE = "audience:ordinary"

#: Columns saying where a row is stored and by which writer, not what it holds.
STORAGE_COLUMNS = frozenset({"owner_kind", "owner_id", "creator", "writer_version"})

Row = Mapping[Any, Any]


@dataclass(frozen=True)
class Replacement:
    """Every family compared, and the readers' full rows of each family where they
    differ from the owner's; an empty tuple replaces a family with no rows."""

    compared: frozenset[str]
    families: Mapping[str, tuple[Row, ...]]


def _typed(value: Any) -> Any:
    """*value* with each scalar's type beside it, so 1, 1.0 and True differ, and each
    mapping's keys sorted, so key order does not."""
    if isinstance(value, Mapping):
        return tuple(sorted((key, _typed(item)) for key, item in value.items()))
    if isinstance(value, list | tuple):
        return tuple(_typed(item) for item in value)
    # Review (STA-878a local): float `==` holds because no NaN reaches a totals row.
    # Ingest refuses a non-finite reward (`collect_reward_dimensions`), and the timeout
    # and refusal backfills write only 0.
    return type(value).__name__, value


def _held(rows: Iterable[Row]) -> Counter[Any]:
    """*rows* as a multiset of what each holds, typed, with storage columns left out."""
    return Counter(
        tuple(
            (name, _typed(row[name]))
            for name in TOTALS_COLUMNS
            if name not in STORAGE_COLUMNS
        )
        for row in rows
    )


def family_replacement(
    base: Iterable[Row], reader: Iterable[Row], families: Collection[str] = ()
) -> Replacement:
    """Compare *base* and *reader* rows per `task_key` over *families* and every key
    either side holds; a family differing in any row, either way, is replaced whole."""
    sides: dict[str, tuple[list[Row], list[Row]]] = {key: ([], []) for key in families}
    for side, rows in enumerate((base, reader)):
        for row in rows:
            sides.setdefault(row["task_key"], ([], []))[side].append(row)
    return Replacement(
        compared=frozenset(sides),
        families={
            key: tuple(readers)
            for key, (owners, readers) in sorted(sides.items())
            if _held(owners) != _held(readers)
        },
    )


async def reader_totals(
    session: AsyncSession, benchmark_id: UUID, families: Collection[Family] | None
) -> list[Row]:
    """The benchmark's totals of *families* (every family when None) as its ordinary
    readers read them, in its grant or publication context with no account."""
    owner = ("benchmark", benchmark_id, ORDINARY_AUDIENCE)
    rows: list[Row] = []
    for totals in scope_totals(reader_group_scope(benchmark_id), owner, families):
        rows.extend((await session.execute(totals)).mappings())
    return rows


async def reader_replacement(
    session: AsyncSession,
    benchmark_id: UUID,
    families: Collection[Family] | None = None,
) -> Replacement:
    """Compare the readers' totals of *families* with the owner's stored rows, which a
    caller has just rewritten in this transaction; every family when None."""
    stored = LeaderboardTaskTotals
    base = sa.select(*(stored.__table__.c[name] for name in TOTALS_COLUMNS)).where(
        stored.owner_kind == "benchmark",
        stored.owner_id == benchmark_id,
        stored.creator == "",
    )
    keys = [family_key(*family) for family in sorted(families or ())]
    if families is not None:
        base = base.where(stored.task_key == sa.any_(text_array(keys)))
    owners = list((await session.execute(base)).mappings())
    readers = await reader_totals(session, benchmark_id, families)
    return family_replacement(owners, readers, keys)
