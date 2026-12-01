"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from custom_benchmark_rounds_api_support import OWNER

from ge_api.testing import as_user


async def _save_source(
    client, benchmark, group, *, ignore_versions=False, task_ids=None, user=OWNER
):
    """Choose a source and matching mode using the current concurrency token."""
    settings = (
        await client.get(
            f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
            headers=as_user(user),
            params={"source_group_id": str(group.group_id)},
        )
    ).json()
    source = next(
        (g for g in settings["run_groups"] if g["group_id"] == str(group.group_id)), {}
    )
    return await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/settings",
        headers=as_user(user),
        json={
            "version": settings["version"],
            "task_ids": task_ids,
            "source_group_id": str(group.group_id),
            "source_version": source.get("version"),
            "ignore_task_versions": ignore_versions,
        },
    )
