"""Where each owner kind's model setups live: the settings column naming the owner and
the table storing each setup's page and board, stated once for every reader."""

from typing import Any

from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeModelStats,
    LeaderboardModelSettings,
)

#: Each owner kind's column on a setup's settings row.
SETTINGS_OWNER_COLUMNS = {
    "benchmark": LeaderboardModelSettings.custom_benchmark_id,
    "dataset": LeaderboardModelSettings.dataset_id,
}
#: Each owner kind's stored setup table and its owner column.
SETUP_TABLES: dict[str, tuple[Any, str]] = {
    "benchmark": (AnalyzeModelStats, "benchmark_id"),
    "dataset": (AnalyzeDatasetModelStats, "dataset_id"),
}


def setup_kind(settings: LeaderboardModelSettings) -> str:
    """The owner kind a setup is stored under."""
    return "benchmark" if settings.custom_benchmark_id is not None else "dataset"
