"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from custom_benchmark_rounds_api_support import (
    OWNER,
    _group,
)

from ge_api.services.run_groups import (
    custom_benchmark_digest,
    retain_benchmark_snapshot,
)
from ge_api.testing import (
    as_user,
)


async def _launch(session, benchmark, tasks, full):
    """Retain full membership on a selected launch."""
    group = await _group(session, benchmark, tasks)
    group.total_task_count = len(full)
    group.dataset_manifest_digest = custom_benchmark_digest(
        benchmark.benchmark_id, list(enumerate(full))
    )
    group.benchmark_snapshot_digest = await retain_benchmark_snapshot(
        session, benchmark.benchmark_id, {str(t.task_id): t.digest for t in full}
    )
    await session.flush()
    return group


async def _read(client, benchmark, user=OWNER, **params):
    """Read a revision as the selected principal."""
    return await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        headers=as_user(user),
        params=params,
    )
