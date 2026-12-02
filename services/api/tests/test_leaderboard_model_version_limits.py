"""Model-group task versions fit the integer column used by evidence queries."""

import httpx
import pytest
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import ADMIN, OWNER, _benchmark, _trial
from leaderboard_model_groups_support import _body, _group, _settings, _url
from pydantic import ValidationError
from analyze_board_public_support import _dataset, _round

from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.testing import as_user

MAX_TASK_VERSION = 2_147_483_647


@pytest.mark.parametrize("field", ["task_version_from", "task_version_to"])
@pytest.mark.parametrize("value", [-1, 0, MAX_TASK_VERSION + 1, 10**30])
def test_model_task_version_rejects_values_outside_column_range(field, value):
    """Both boundaries reject nonpositive and out-of-column-range integers."""
    with pytest.raises(ValidationError) as raised:
        LeaderboardModelSettingsWrite.model_validate(
            {"version": "current", "task_ids": [], "groups": [_group(**{field: value})]}
        )
    error = raised.value.errors()[0]
    assert error["loc"] == ("groups", 0, field)
    assert error["type"] == ("greater_than_equal" if value < 1 else "less_than_equal")


@pytest.mark.parametrize("field", ["task_version_from", "task_version_to"])
@pytest.mark.parametrize("value", [1, MAX_TASK_VERSION])
def test_model_task_version_accepts_column_range_edges(field, value):
    """The complete positive PostgreSQL integer range remains available."""
    body = {
        "version": "current",
        "task_ids": [],
        "groups": [_group(**{field: value})],
    }
    assert (
        LeaderboardModelSettingsWrite.model_validate(body).model_dump(mode="json")
        == body
    )


async def _scored_owner(session, audience):
    """Seed one version-one scored task using production-shaped run fixtures."""
    if audience == "benchmark":
        benchmark, tasks = await _benchmark(session, 1)
        run = await _launch(session, benchmark, tasks, tasks)
        await _trial(session, run, tasks[0], reward=1)
        return _url(benchmark), {}, OWNER, _group()
    dataset, tasks, _ = await _dataset(session, tasks=1)
    await _round(session, tasks, rewards=(1,))
    return (
        f"/datasets/{dataset}/leaderboard/model-groups",
        {"kind": audience},
        ADMIN if audience == "public" else OWNER,
        _group(model_name="gpt-test"),
    )






