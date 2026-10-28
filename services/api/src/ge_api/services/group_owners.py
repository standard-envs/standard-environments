"""Who saved a list of leaderboard groups, and so which `leaderboard_groups` rows hold
them and what kind a new row takes."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark, LeaderboardGroup


@dataclass(frozen=True, slots=True)
class GroupOwner:
    """A custom benchmark's groups: one list every editor of the benchmark shares."""

    benchmark_id: UUID
    kind: str = "benchmark"

    def holds(self) -> sa.ColumnElement[bool]:
        """The rows this owner saved."""
        return LeaderboardGroup.custom_benchmark_id == self.benchmark_id

    async def definitions(self, session: AsyncSession) -> list[dict[str, Any]]:
        """The saved group definitions in the editor's order; none while untouched."""
        return list(
            await session.scalars(
                sa.select(LeaderboardGroup.definition)
                .where(self.holds())
                .order_by(LeaderboardGroup.position)
            )
        )

    def row(
        self, group_id: UUID, position: int, definition: dict[str, Any]
    ) -> LeaderboardGroup:
        """A new saved group at *position* in this owner's list."""
        return LeaderboardGroup(
            group_id=group_id,
            custom_benchmark_id=self.benchmark_id,
            kind=self.kind,
            position=position,
            definition=definition,
        )


def benchmark_owner(benchmark: CustomBenchmark) -> GroupOwner:
    """The owner of a custom benchmark's saved groups."""
    return GroupOwner(benchmark.benchmark_id)
