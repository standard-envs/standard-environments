"""Where each owner kind's model setups live: the settings column naming the owner and
the table storing each setup's page and board, stated once for every reader."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeModelStats,
    LeaderboardModelSettings,
)


@dataclass(frozen=True)
class SetupKind:
    """One owner kind's setups: the settings column naming the owner, and the table
    storing each setup's page and board with that table's owner column."""

    settings_column: Any
    table: type[AnalyzeModelStats | AnalyzeDatasetModelStats]
    owner_column: str


#: Each owner kind's setups, one row per kind.
SETUP_KINDS = {
    "benchmark": SetupKind(
        LeaderboardModelSettings.custom_benchmark_id, AnalyzeModelStats, "benchmark_id"
    ),
    "dataset": SetupKind(
        LeaderboardModelSettings.dataset_id, AnalyzeDatasetModelStats, "dataset_id"
    ),
}


def setup_kind(settings: LeaderboardModelSettings) -> str:
    """The owner kind a setup is stored under."""
    return "benchmark" if settings.custom_benchmark_id is not None else "dataset"


async def lock_setup(session: AsyncSession, settings_id: UUID) -> None:
    """Take a setup's lock for this transaction, so its builds and a save take turns
    without holding its row, which every scoring commit marks."""
    await session.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtext(f"analyze-setup:{settings_id}")
            )
        )
    )
