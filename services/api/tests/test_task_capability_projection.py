"""Task detail and workspace capabilities agree across sharing and version states."""

import hashlib
from uuid import UUID

import pytest
from custom_benchmark_rounds_api_support import OWNER, STRANGER
from test_private_versions import _fork

from ge_api.db.tables import Task
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user


@pytest.mark.parametrize(
    "actor,edit,superseded,expected",
    [
        (OWNER, False, False, (True, True)),
        (STRANGER, False, False, (False, False)),
        (STRANGER, True, False, (True, True)),
        ("dev-lab", True, False, (False, False)),
        (STRANGER, True, True, (True, False)),
    ],
)
async def test_task_capability_response_parity(
    session, client, users, bundle_storage, tmp_path, actor, edit, superseded, expected
):
    """Both read surfaces keep execution and save authority independent."""
    fork = await _fork(session, client, bundle_storage, tmp_path, into=1)
    task_id = UUID(fork["task"]["task_id"])
    if actor != OWNER:
        session.add(
            CustomBenchmarkShare(
                benchmark_id=UUID(fork["benchmarks"][0]),
                user_id=actor,
                granted_by=OWNER,
                can_edit=edit,
            )
        )
    if superseded:
        task = await session.get(Task, task_id)
        successor = Task(
            org=task.org,
            name=task.name,
            version=task.version + 1,
            digest="sha256:" + hashlib.sha256(b"successor").hexdigest(),
            archive_digest=task.archive_digest,
            contributor_id=task.contributor_id,
            visibility=task.visibility,
            title=task.title,
        )
        session.add(successor)
        await session.flush()
        task.superseded_by_task_id = successor.task_id
    await session.flush()
    for suffix in ("", "/workspace"):
        response = await client.get(f"/tasks/{task_id}{suffix}", headers=as_user(actor))
        assert response.status_code == 200, response.text
        assert (
            response.json()["can_run"],
            response.json()["can_save_private"],
        ) == expected
