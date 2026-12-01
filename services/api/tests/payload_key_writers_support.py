"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from ge_core.harbor.trajectory_metrics import (
    summarize_trajectories,
)

#: A retained-metrics summary as ingest stores one: the summary and its trajectories.
SUMMARY = {
    **summarize_trajectories(
        [{"agent": {"model_name": "claude-haiku-5-5"}}], [{"total_cost_usd": 0.1}]
    ),
    "trajectories": [
        {
            "name": "agent",
            "model_name": "claude-haiku-5-5",
            "metrics": {"total_cost_usd": 0.1},
        }
    ],
}
