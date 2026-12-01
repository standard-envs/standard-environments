"""Analyze runs only when someone starts it: no saved group can be watched, so a run's
end launches no analysis."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import ADMIN, OWNER
from test_analyze_board_public import _dataset, _group
from test_run_ends import _saved_group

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


@pytest.mark.parametrize(
    "lane", [_benchmark_watch, _dataset_watch], ids=["benchmark", "dataset"]
)
async def test_no_group_can_be_watched(client, session, users, lane) -> None:  # noqa: ANN001
    """Neither a benchmark's group nor a dataset's has a watch to read or turn on."""
    url, user = await lane(client, session)
    headers = as_user(user)

    assert (await client.get(url, headers=headers)).status_code == 404
    turned_on = await client.put(url, json={"watched": True}, headers=headers)
    assert turned_on.status_code == 404


async def test_no_route_serves_a_watch(api_app) -> None:  # noqa: ANN001
    """No served path ends in /watch, so the 404s above are the routes' absence."""
    assert not [path for path in api_app.openapi()["paths"] if path.endswith("/watch")]


# No run-end integration test asserts zero analyses: on main the launch was a callback
# the worker's serve() handed AnalyzeRebuildActivities, so such a test passes on main
# too. The constructor now takes only sessions (mypy holds the worker's call), and this
# test holds the launcher's module (2026-11-21 review).
def test_the_run_end_launcher_module_is_gone() -> None:
    """The module that started an analysis when a watched run ended went with the
    watch routes, and nothing may bring it back unused."""
    removed = "services/api/src/ge_api/services/watched_groups.py"
    assert not (Path(__file__).resolve().parents[3] / removed).exists()


async def test_the_watched_table_outlives_its_readers_by_one_release(session) -> None:  # noqa: ANN001
    """The image serving between Migrate and Deploy reads `watched_groups`, so this
    release keeps the table and a later migration drops it."""
    found = await session.scalar(sa.text("select to_regclass('watched_groups')"))
    assert found is not None
