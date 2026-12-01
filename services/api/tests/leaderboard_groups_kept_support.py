"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from uuid import uuid4

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
)

from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.testing import (
    as_user,
)


async def _settings(client, benchmark):
    """Read the owner's saved-group document."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _save(client, benchmark, settings, group):
    """Append an explicit group while retaining the original comparison."""
    return await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": [*settings["groups"], group]},
    )


async def _preview(client, benchmark, group):
    """Preview one comparison without changing its saved settings."""
    response = await client.post(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/preview",
        headers=as_user(OWNER),
        json=group,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _exclusion_of(session, config, harness_models, *, in_run=True):
    """The exclusion `classify_executions` gives one execution of *config* under a
    group allowing codex 1.0 with *harness_models*."""

    from sqlalchemy.dialects.postgresql import JSONB

    from ge_api.services.leaderboard_groups import classify_executions

    run = str(uuid4())
    row = {
        "task_org": "org",
        "family_name": "task",
        "executed_version": 1,
        "round_pool": run if in_run else None,
        "config": config,
    }
    executions = (
        sa.func.jsonb_to_recordset(sa.literal([row], JSONB))
        .table_valued(
            sa.column("task_org", sa.Text),
            sa.column("family_name", sa.Text),
            sa.column("executed_version", sa.Integer),
            sa.column("round_pool", sa.Text),
            sa.column("config", JSONB),
        )
        .render_derived(name="executions", with_types=True)
    )
    group = LeaderboardComparisonGroup(
        group_id=uuid4(),
        name="g",
        harness_versions={"codex": ["1.0"]},
        harness_models=harness_models,
    )
    classified = classify_executions(
        executions, {("org", "task"): "task"}, group, {run}
    ).subquery()
    return await session.scalar(sa.select(classified.c.exclusion))
