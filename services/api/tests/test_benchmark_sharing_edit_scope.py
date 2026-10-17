"""Shared task edits follow only live benchmarks within the editor's authority."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmarks_api import OWNER, STRANGER
from test_private_versions import _edit, _fork, _save

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user


async def test_shared_save_only_repoints_benchmarks_with_edit_grants(
    session, client, users, bundle_storage, tmp_path
):
    """An editor's version must not move an unrelated or View-only benchmark."""
    fork = await _fork(session, client, bundle_storage, tmp_path, into=3)
    editable, unrelated, view_only = fork["benchmarks"]
    session.add_all(
        [
            CustomBenchmarkShare(
                benchmark_id=UUID(editable),
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=True,
            ),
            CustomBenchmarkShare(
                benchmark_id=UUID(view_only),
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=False,
            ),
        ]
    )
    await session.flush()
    old_id = fork["task"]["task_id"]
    draft = await _edit(client, old_id, "Scoped edit.\n", user=STRANGER)
    saved = await _save(client, draft, user=STRANGER)
    assert saved.status_code == 201, saved.text
    members = dict(
        (
            await session.execute(
                sa.select(
                    CustomBenchmarkTask.benchmark_id, CustomBenchmarkTask.task_id
                ).where(CustomBenchmarkTask.benchmark_id.in_(fork["benchmarks"]))
            )
        ).all()
    )
    assert str(members[UUID(editable)]) == saved.json()["task_id"]
    assert str(members[UUID(unrelated)]) == old_id
    assert str(members[UUID(view_only)]) == old_id


@pytest.mark.parametrize("closed_field", ["archived_at", "deletion_started_at"])
@pytest.mark.parametrize("operation", ["draft", "save"])
async def test_closed_shared_benchmark_retains_reads_but_denies_task_edits(
    session, client, users, bundle_storage, tmp_path, closed_field, operation
):
    """Closing the only editable benchmark removes draft and save authority."""
    fork = await _fork(session, client, bundle_storage, tmp_path, into=1)
    benchmark_id = UUID(fork["benchmarks"][0])
    task_id = fork["task"]["task_id"]
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id, user_id=STRANGER, granted_by=OWNER, can_edit=True
        )
    )
    await session.flush()
    draft = await _edit(client, task_id, "Prepared before closure.\n", user=STRANGER)
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark_id)
        .values({closed_field: datetime.now(UTC)})
    )
    await session.commit()
    workspace = await client.get(
        f"/tasks/{task_id}/workspace", headers=as_user(STRANGER)
    )
    assert workspace.status_code == 200, workspace.text
    assert workspace.json()["can_save_private"] is False
    response = (
        await client.post(f"/tasks/{task_id}/drafts", headers=as_user(STRANGER))
        if operation == "draft"
        else await _save(client, draft, user=STRANGER)
    )
    assert response.status_code == 404, response.text
