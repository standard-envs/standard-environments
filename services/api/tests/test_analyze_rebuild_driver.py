"""The synchronous Analyze rebuild driver follows the worker's pass results."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, call
from uuid import UUID

import pytest

from ge_api.services import analyze_rebuild, analyze_stats
from ge_api.services.analyze_rebuild import RebuildPass


@pytest.mark.parametrize(
    ("first_result", "first_passes"),
    [
        pytest.param(RebuildPass(again=True), 2, id="marked-again"),
        pytest.param(RebuildPass(again=True, failed=True), 1, id="failed-pass"),
    ],
)
async def test_rebuild_driver_follows_only_successful_again(
    monkeypatch, first_result, first_passes
):
    """Follow successful passes for an owner before moving to the next."""
    first = ("benchmark", UUID(int=1))
    second = ("benchmark", UUID(int=2))

    @asynccontextmanager
    async def sessions():
        """Supply a session for the initial owner read."""
        yield object()

    monkeypatch.setattr(
        analyze_stats, "marked_owners", AsyncMock(return_value={first, second})
    )
    rebuild = AsyncMock(side_effect=[first_result, RebuildPass(), RebuildPass()])
    monkeypatch.setattr(analyze_rebuild, "rebuild_owner", rebuild)

    assert await analyze_rebuild.rebuild_all_marked(sessions) == 2
    assert rebuild.await_args_list == [call(sessions, *first)] * first_passes + [
        call(sessions, *second)
    ]
