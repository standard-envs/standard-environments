"""Who saved a list of leaderboard groups, and so which `leaderboard_groups` rows hold
them and what kind a new row takes."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import CustomBenchmark, LeaderboardGroup


@dataclass(frozen=True, slots=True)
class GroupOwner:
    """A custom benchmark's groups, one list its editors share; or a dataset's public
    groups (an admin's) or one user's custom groups on it (`created_by`'s alone)."""

    benchmark_id: UUID | None = None
    kind: str = "benchmark"
    dataset_id: UUID | None = None
    created_by: str | None = None

    def holds(self) -> sa.ColumnElement[bool]:
        """The rows this owner saved."""
        if self.dataset_id is None:
            return LeaderboardGroup.custom_benchmark_id == self.benchmark_id
        held = sa.and_(
            LeaderboardGroup.dataset_id == self.dataset_id,
            LeaderboardGroup.kind == self.kind,
        )
        if self.created_by is None:
            return held
        return held & (LeaderboardGroup.created_by == self.created_by)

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
            dataset_id=self.dataset_id,
            kind=self.kind,
            created_by=self.created_by,
            position=position,
            definition=definition,
        )


def benchmark_owner(benchmark: CustomBenchmark) -> GroupOwner:
    """The owner of a custom benchmark's saved groups."""
    return GroupOwner(benchmark.benchmark_id)


def benchmarks_hold(benchmark_ids: list[UUID]) -> sa.ColumnElement[bool]:
    """The rows these custom benchmarks saved, as `holds()` for each, in one array
    bind however many there are."""
    return LeaderboardGroup.custom_benchmark_id == sa.any_(uuid_array(benchmark_ids))


def dataset_owner(dataset_id: UUID, kind: str, created_by: str) -> GroupOwner:
    """A dataset's public groups, or `created_by`'s custom groups on it."""
    return GroupOwner(
        kind=kind,
        dataset_id=dataset_id,
        created_by=created_by if kind == "custom" else None,
    )
