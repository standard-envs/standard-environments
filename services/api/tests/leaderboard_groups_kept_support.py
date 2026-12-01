"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from custom_benchmark_rounds_api_support import (
    OWNER,
)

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
