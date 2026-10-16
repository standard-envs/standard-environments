"""Bound private leaderboard reads before decoding rows or aggregating scores."""

from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

MAX_READ_ROWS = 10_000
MAX_READ_BYTES = 8 * 1024 * 1024
MAX_AGGREGATION_CELLS = 250_000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class LeaderboardCapacityExceeded(RuntimeError):
    """The history exceeds the synchronous leaderboard's bounded workload."""


def capacity_error() -> LeaderboardCapacityExceeded:
    """Explain refusal without silently truncating the ranked population."""
    return LeaderboardCapacityExceeded(
        "benchmark history exceeds the interactive leaderboard capacity; "
        "individual run scores remain available"
    )


@dataclass
class ReadBudget:
    """Account for all metadata and trial rows in one leaderboard request."""

    rows: int = 0
    bytes: int = 0

    async def read(
        self, session: AsyncSession, statement: sa.Select[Any]
    ) -> list[sa.Row[Any]]:
        """Guard row count and uncompressed JSON bytes in SQL before materializing."""
        rows_left = MAX_READ_ROWS - self.rows
        bytes_left = MAX_READ_BYTES - self.bytes
        limited = statement.limit(rows_left + 1)
        probe = limited.subquery()
        # Keep PostgreSQL from recomputing the size aggregate for each returned row.
        metrics = (
            sa.select(
                sa.func.count().label("budget_rows"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.func.octet_length(
                            sa.cast(sa.func.to_jsonb(probe.table_valued()), sa.Text)
                        )
                    ),
                    0,
                ).label("budget_bytes"),
            )
            .select_from(probe)
            .cte()
            .prefix_with("MATERIALIZED")
        )
        count, size = (await session.execute(sa.select(metrics))).one()
        if count > rows_left or size > bytes_left:
            raise capacity_error()
        if count == 0:
            return []
        # Recheck inside the read statement: concurrent writes cannot bypass admission.
        guarded = limited.add_columns(
            metrics.c.budget_rows, metrics.c.budget_bytes
        ).join(metrics, sa.true())
        guarded = guarded.where(
            metrics.c.budget_rows <= rows_left, metrics.c.budget_bytes <= bytes_left
        )
        result = list((await session.execute(guarded)).all())
        if not result:
            raise capacity_error()
        self.rows += len(result)
        self.bytes += int(result[0][-1]) if result else 0
        return result
