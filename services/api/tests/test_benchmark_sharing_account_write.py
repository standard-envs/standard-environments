"""Benchmark Edit grants augment account write authority without creating it."""

import pytest
import sqlalchemy as sa
from test_benchmark_sharing_forks import _shared_parent
from test_forks_api import FORKER

from ge_api.db.tables import CustomBenchmark, TaskShare
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services.visibility import may_edit
from ge_api.testing import as_user
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("actor", ["dev-lab", "dev-reviewer", "dev-dev", "dev-admin"])
async def test_benchmark_edit_needs_account_write_for_authoring(
    client, session, users, bundle_storage, tmp_path, actor
):
    """LAB retains task reads but cannot create, resume, write, configure or compile."""
    task = await _shared_parent(session, bundle_storage, tmp_path, edit=True)
    task_id = task.task_id
    benchmark_id = await session.scalar(sa.select(CustomBenchmarkShare.benchmark_id))
    if actor != "dev-reviewer":
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark_id,
                user_id=actor,
                granted_by=FORKER,
                can_edit=True,
            )
        )
    await session.flush()
    writable = actor != "dev-lab"
    observed = {}
    for path in (
        f"/tasks/{task_id}",
        f"/tasks/{task_id}/workspace",
        f"/custom-benchmarks/{benchmark_id}",
    ):
        response = await client.get(path, headers=as_user(actor))
        assert response.status_code == 200, response.text
        if path.endswith("/workspace"):
            observed["task_edit"] = response.json()["can_edit"]
            observed["task_save"] = response.json()["can_save_private"]
        elif path.startswith("/custom-benchmarks/"):
            observed["benchmark_edit"] = response.json()["can_edit"]
    created = await client.post(f"/tasks/{task_id}/drafts", headers=as_user(actor))
    observed["create"] = created.status_code
    owned = await client.post(f"/tasks/{task_id}/drafts", headers=as_user(FORKER))
    assert owned.status_code == 200, owned.text
    draft = owned.json()
    resumed = await client.post(f"/tasks/{task_id}/drafts", headers=as_user(actor))
    observed["resume"] = resumed.status_code
    for operation in ("file", "config", "compile"):
        revision = draft["current"]["revision_id"]
        base = f"/drafts/{draft['draft_id']}"
        if operation == "file":
            response = await client.put(
                f"{base}/files/instruction.md",
                headers=as_user(actor),
                json={
                    "content": "Authorized edit.\n",
                    "expected_revision_id": revision,
                },
            )
        elif operation == "config":
            response = await client.patch(
                f"{base}/config",
                headers=as_user(actor),
                json={
                    "description": "Authorized description",
                    "expected_revision_id": revision,
                },
            )
        else:
            response = await client.post(
                f"{base}/compile",
                headers=as_user(actor),
                json={
                    "expected_revision_id": revision,
                    "schema_digest": task_authoring_schema()["schema_digest"],
                    "config_operations": [
                        {"op": "set", "path": ["environment", "cpus"], "value": 4}
                    ],
                },
            )
        observed[operation] = response.status_code
        if response.status_code == 200:
            draft = (
                response.json()["draft"] if operation == "compile" else response.json()
            )

    assert observed == {
        "task_edit": writable,
        "task_save": writable,
        "benchmark_edit": writable,
        **{
            operation: 200 if writable else 404
            for operation in ("create", "resume", "file", "config", "compile")
        },
    }


async def test_lab_benchmark_owner_can_share_but_cannot_author_capability(
    client, session, users, bundle_storage, tmp_path
):
    """Grant-management ownership does not imply the account's authoring capability."""
    await _shared_parent(session, bundle_storage, tmp_path)
    benchmark = await session.scalar(sa.select(CustomBenchmark))
    benchmark.owner_id = "dev-lab"
    await session.flush()
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}", headers=as_user("dev-lab")
    )
    assert response.status_code == 200, response.text
    assert response.json()["can_share"] is True
    assert response.json()["can_edit"] is False


@pytest.mark.parametrize("independent", ["owner", "direct_share"])
async def test_lab_independent_task_edit_contract_is_unchanged(
    session, users, bundle_storage, tmp_path, independent
):
    """Only benchmark-derived authority changes; existing task rights are preserved."""
    task = await _shared_parent(session, bundle_storage, tmp_path)
    if independent == "owner":
        task.contributor_id = "dev-lab"
    else:
        task.visibility = TaskVisibility.COLLABORATIVE
        session.add(
            TaskShare(
                task_id=task.task_id,
                user_id="dev-lab",
                granted_by=FORKER,
                can_edit=True,
            )
        )
    await session.flush()
    assert await may_edit(session, task, Principal(user_id="dev-lab", role=Role.LAB))
