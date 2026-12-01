"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from uuid import uuid4

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
)

from ge_api.db.tables import LeaderboardModelSettings
from ge_api.testing import (
    as_user,
)


def _url(benchmark):
    """The independent model-group collection of this benchmark."""
    return f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"


def _group(name="Model A", **changes):
    """An exact model tuple pooling selected versions and harness releases."""
    return {
        "group_id": str(uuid4()),
        "name": name,
        "model_provider": "openai",
        "model_name": "model-a",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 3,
        "harness_versions": {"codex": ["1.0.0", "2.0.0"], "claude-code": ["1.0.0"]},
        **changes,
    }


async def _settings(client, url, user=OWNER, **params):
    """Read one audience's setup with its current optimistic token."""
    response = await client.get(f"{url}/settings", headers=as_user(user), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _body(settings, groups):
    """Select all offered task families and the requested ordered model rows."""
    return {
        "version": settings["version"],
        "task_ids": [task["task_id"] for task in settings["tasks"]],
        "groups": groups,
    }


async def _setup_row(session, benchmark):
    """The benchmark's saved model setup."""
    return await session.scalar(
        sa.select(LeaderboardModelSettings).where(
            LeaderboardModelSettings.custom_benchmark_id == benchmark.benchmark_id
        )
    )
