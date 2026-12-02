"""Analyze runs only when someone starts it: no saved group can be watched, so a run's
end launches no analysis."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import ADMIN, OWNER
from analyze_board_public_support import _dataset, _group
from run_ends_support import _saved_group

from ge_api.testing import as_user, drain_score_queue


async def _benchmark_watch(client, session) -> tuple[str, str]:  # noqa: ANN001
    """A saved benchmark group's former watch route, and its owner."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    group = await _saved_group(client, session, benchmark)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/{group}"
    return f"{path}/watch", OWNER


async def _dataset_watch(_client, session) -> tuple[str, str]:  # noqa: ANN001
    """A public dataset group's former watch route, and the admin who keeps it."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    return f"/datasets/{dataset}/leaderboard/groups/{group}/watch", ADMIN






# No run-end integration test asserts zero analyses: on main the launch was a callback
# the worker's serve() handed AnalyzeRebuildActivities, so such a test passes on main
# too. The constructor now takes only sessions (mypy holds the worker's call), and this
# test holds the launcher's module (2026-11-21 review).
def test_the_run_end_launcher_module_is_gone() -> None:
    """The module that started an analysis when a watched run ended went with the
    watch routes, and nothing may bring it back unused."""
    removed = "services/api/src/ge_api/services/watched_groups.py"
    assert not (Path(__file__).resolve().parents[3] / removed).exists()


