"""Model-group task versions fit the integer column used by evidence queries."""

import pytest
from leaderboard_model_groups_support import _group
from pydantic import ValidationError

from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite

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
