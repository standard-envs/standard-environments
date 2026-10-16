"""Custom launches authorize selected tasks while retaining full snapshots."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import _benchmark, _request
from test_custom_benchmarks_api import OWNER, STRANGER

from ge_api.db.tables import (
    BenchmarkMembershipSnapshot,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    TaskShare,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.run_groups import custom_benchmark_digest
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility

LAB = "dev-lab"


async def _custom(session, actor, count=1):
    """Use launch-ready tasks in a private benchmark shared with an Edit grant."""
    dataset_id, tasks = await _benchmark(session, count=count)
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name="Execution authority",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        task.contributor_id = OWNER
        task.visibility = TaskVisibility.PRIVATE
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=actor,
            granted_by=OWNER,
            can_edit=True,
        )
    )
    await session.flush()
    body = _request(dataset_id, tasks, key="custom-access")
    body.pop("dataset_id")
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    return benchmark, tasks, body


@pytest.mark.parametrize(
    "authority", ["lab_edit", "contributor_edit", "owner", "public", "direct_share"]
)
async def test_custom_run_checks_selected_task_execution_rights(
    client, session, users, authority
):
    """A benchmark Edit grant cannot manufacture account execution authority."""
    actor = STRANGER if authority == "contributor_edit" else LAB
    _, tasks, body = await _custom(session, actor)
    if authority == "owner":
        tasks[0].contributor_id = actor
    elif authority == "public":
        tasks[0].visibility = TaskVisibility.BENCHMARK
    elif authority == "direct_share":
        tasks[0].visibility = TaskVisibility.SHARED
        session.add(
            TaskShare(
                task_id=tasks[0].task_id,
                user_id=actor,
                granted_by=OWNER,
                can_edit=False,
            )
        )
    await session.flush()
    response = await client.post("/run-groups", json=body, headers=as_user(actor))
    assert response.status_code == (409 if authority == "lab_edit" else 202), (
        response.text
    )
    if authority == "lab_edit":
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 0
        )
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(RunGroup)) == 0
        )


@pytest.mark.parametrize("selection", ["public", "private", "both", "all"])
async def test_mixed_selection_checks_only_selected_tasks_and_keeps_full_snapshot(
    client, session, users, selection
):
    """Allowed subsets retain the full source digest; forbidden selections fail."""
    benchmark, tasks, body = await _custom(session, LAB, count=2)
    tasks[0].visibility = TaskVisibility.BENCHMARK
    await session.flush()
    if selection == "all":
        body["selection"] = {"mode": "all"}
    else:
        selected = (
            tasks if selection == "both" else [tasks[0 if selection == "public" else 1]]
        )
        body["selection"] = {
            "mode": "subset",
            "task_ids": [str(t.task_id) for t in selected],
        }
    response = await client.post("/run-groups", json=body, headers=as_user(LAB))
    if selection != "public":
        assert response.status_code == 409, response.text
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == 0
        )
        return
    assert response.status_code == 202, response.text
    data = response.json()
    assert data["total_task_count"] == 2
    assert len(data["children"]) == 1
    group = await session.get(RunGroup, UUID(data["group_id"]))
    assert group.dataset_manifest_digest == custom_benchmark_digest(
        benchmark.benchmark_id, list(enumerate(tasks))
    )
    snapshot = await session.get(
        BenchmarkMembershipSnapshot,
        (benchmark.benchmark_id, group.benchmark_snapshot_digest),
    )
    assert {row["task_id"] for row in snapshot.members} == {
        str(t.task_id) for t in tasks
    }


async def test_comparison_uses_same_selected_task_execution_gate(
    client, session, users
):
    """Comparisons refuse forbidden selections before creating any child jobs."""
    _, _, body = await _custom(session, LAB)
    run = body.pop("run")
    body["runs"] = [run, run]
    response = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(LAB)
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "the exact task selection is not runnable"
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )


async def test_rerun_rechecks_lab_execution_access(client, session, users):
    """A prior public launch cannot keep executing a task through only a LAB grant."""
    from ge_core.ports.runner import RunStatus

    _, tasks, body = await _custom(session, LAB)
    tasks[0].visibility = TaskVisibility.BENCHMARK
    await session.flush()
    launched = await client.post("/run-groups", json=body, headers=as_user(LAB))
    assert launched.status_code == 202, launched.text
    group_id = launched.json()["group_id"]
    tasks[0].visibility = TaskVisibility.PRIVATE
    await session.execute(
        sa.update(JobSubmission).values(
            status=RunStatus.SUCCEEDED, terminal_status=RunStatus.SUCCEEDED
        )
    )
    await session.flush()
    response = await client.post(
        f"/run-groups/{group_id}/rerun",
        json={"idempotency_key": "lab-again"},
        headers=as_user(LAB),
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "the exact task selection is not runnable"
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 1
    )
