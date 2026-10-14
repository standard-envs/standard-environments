"""Production launch capture retains full membership even for one selected task."""

from uuid import UUID

import pytest
from test_run_groups_drafts import OWNER, _benchmark, _draft, _pick, _request

from ge_api.db.tables import RunGroup
from ge_api.testing import as_user


@pytest.mark.parametrize("override", [False, True])
async def test_subset_launch_retains_full_executed_snapshot(
    client, session, users, bundle_storage, override
):
    """A partial launch records unselected pins and the selected executed revision."""
    benchmark_id, tasks = await _benchmark(session, bundle_storage)
    revision = (
        await _draft(
            session, bundle_storage, tasks[0], {"instruction.md": b"Changed rubric.\n"}
        )
        if override
        else None
    )
    body = _request(
        benchmark_id,
        "snapshot",
        {str(tasks[0].task_id): _pick(revision)} if revision else None,
    )
    body["selection"] = {"mode": "subset", "task_ids": [str(tasks[0].task_id)]}
    response = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert response.status_code == 202, response.text
    group = await session.get(RunGroup, UUID(response.json()["group_id"]))
    assert group.selected_task_count == 1
    assert group.benchmark_snapshot == [
        {
            "task_id": str(tasks[0].task_id),
            "task_digest": revision.harbor_digest if revision else tasks[0].digest,
        },
        {"task_id": str(tasks[1].task_id), "task_digest": tasks[1].digest},
    ]
    replay = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert replay.json()["group_id"] == str(group.group_id)


async def test_selection_returns_full_membership_with_subset(
    session, users, bundle_storage
):
    """Selection freezes unselected members with the source digest in one result."""
    from ge_api.schemas import RunGroupSubmitRequest
    from ge_api.services.run_groups import select_tasks
    from ge_core.ports.identity import Principal, Role

    benchmark_id, tasks = await _benchmark(session, bundle_storage)
    body = _request(benchmark_id, "selection-snapshot")
    body["selection"] = {"mode": "subset", "task_ids": [str(tasks[0].task_id)]}
    _, selected, total, membership = await select_tasks(
        session,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        RunGroupSubmitRequest.model_validate(body),
    )
    assert [row.task.task_id for row in selected] == [tasks[0].task_id]
    assert total == 2
    assert membership == tuple((str(task.task_id), task.digest) for task in tasks)
