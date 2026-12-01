"""Shared grants opt in to benchmark operations without widening owner-only callers."""

from uuid import UUID

import pytest
from custom_benchmarks_api_support import (
    ADMIN,
    BODY,
    OWNER,
    STRANGER,
    _benchmark_with_forks,
)
from fastapi import HTTPException

from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.run_groups import _select_custom_tasks
from ge_api.services.task_qa_choices import evidence_choices
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("can_edit", [False, True])
async def test_loader_requires_explicit_shared_access(client, session, users, can_edit):
    """Default callers stay owner-only; explicit reads and writes honor each grant."""
    benchmark_id, _ = await _benchmark_with_forks(session, client, 1)
    benchmark_id = UUID(benchmark_id)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.flush()
    recipient = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    with pytest.raises(CustomBenchmarkNotFound):
        await load_owned(session, recipient, benchmark_id)
    assert (
        await load_owned(session, recipient, benchmark_id, edit=False)
    ).owner_id == OWNER
    if can_edit:
        assert (
            await load_owned(session, recipient, benchmark_id, edit=True)
        ).owner_id == OWNER
    else:
        with pytest.raises(CustomBenchmarkNotFound):
            await load_owned(session, recipient, benchmark_id, edit=True)
    for principal in (
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        Principal(user_id=ADMIN, role=Role.ADMIN),
    ):
        assert (await load_owned(session, principal, benchmark_id)).owner_id == OWNER


async def test_shared_editor_only_enters_explicit_benchmark_routes(
    client, session, users
):
    """Edit permits benchmark operations without entering owner-only Task QA."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 2)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=UUID(benchmark_id),
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=True,
        )
    )
    await session.flush()
    headers = as_user(STRANGER)
    path = f"/custom-benchmarks/{benchmark_id}"
    with pytest.raises(HTTPException) as refused:
        await evidence_choices(
            session,
            Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
            UUID(benchmark_id),
        )
    assert refused.value.status_code == 404
    denied = await client.post(
        f"{path}/tasks/append",
        headers=headers,
        json={"tasks": [{"task_id": str(tasks[0].task_id), "digest": tasks[0].digest}]},
    )
    assert denied.status_code == 404, denied.text
    edited = await client.patch(
        path, headers=headers, json={**BODY, "name": "Shared edit"}
    )
    assert edited.status_code == 200, edited.text
    ids = [str(task.task_id) for task in tasks]
    ordered = await client.put(
        f"{path}/tasks",
        headers=headers,
        json={
            "task_ids": list(reversed(ids)),
            "expected_task_ids": ids,
        },
    )
    assert ordered.status_code == 200, ordered.text
    settings = await client.get(f"{path}/leaderboard/settings", headers=headers)
    assert settings.status_code == 200, settings.text
    saved = await client.put(
        f"{path}/leaderboard/settings",
        headers=headers,
        json={
            "version": settings.json()["version"],
            "task_ids": ids,
        },
    )
    assert saved.status_code == 200, saved.text
    selected = await _select_custom_tasks(
        session,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        UUID(benchmark_id),
        None,
    )
    assert len(selected.tasks) == 2
    archived = await client.post(f"{path}/archive", headers=headers)
    assert archived.status_code == 200, archived.text
