"""Only granted group lists disclose the source of a group's withheld summary."""

from datetime import UTC, datetime

import pytest
from run_groups_api_support import USER
from test_custom_benchmark_rounds_api import ADMIN, STRANGER, _benchmark, _group
from test_group_void_rerun import _shared_job
from test_sync_reads import _token, sync_enabled  # noqa: F401 (fixture)

from ge_api.db.tables import RunGroupSummary
from ge_core.models.task import TaskVisibility


@pytest.mark.usefixtures("sync_enabled")
async def test_withheld_grant_names_the_source_only_for_its_readers(
    client, session, users
) -> None:
    """Grant the pending row on a public source and grant nothing once it closes."""
    benchmark, (task,) = await _benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task.visibility = TaskVisibility.BENCHMARK
    group = await _group(session, benchmark, [task], submitted_by=USER)
    _, (trial,), _, _ = await _shared_job(session, group, task, rewards=(0.8,), voids=0)
    trial.owner_only = True
    await session.flush()
    assert await session.get(RunGroupSummary, group.group_id) is None
    token = await _token(client, STRANGER)
    selection = {"group_lists": [{"customBenchmarkId": str(benchmark.benchmark_id)}]}
    headers = {"authorization": f"Bearer {token}"}

    response = await client.post("/sync/authorize", headers=headers, json=selection)
    assert response.status_code == 200, response.text
    assert response.json()["allowed"] == [
        {
            "kind": "run_group_withheld",
            "id": str(group.group_id),
            "source_id": str(benchmark.benchmark_id),
        },
        {"kind": "run_group_list", "id": str(group.group_id)},
    ]

    benchmark.visibility = "private"
    benchmark.published_at = None
    benchmark.published_by = None
    await session.flush()
    denied = await client.post("/sync/authorize", headers=headers, json=selection)
    assert denied.status_code == 200, denied.text
    assert denied.json()["allowed"] == []
