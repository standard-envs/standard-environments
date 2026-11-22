"""Approved generated forks retain private, unapproved version lineage."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from skill2env_support import OWNER, accepted_parent
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import (
    CustomBenchmarkTask,
    Skill2EnvTaskOrigin,
    Task,
    TaskShare,
)
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility


async def _fork(client, task_ids, **target):
    """Call the actual authenticated fork endpoint with selected parent identities."""
    response = await client.post(
        "/forks",
        headers=as_user(OWNER),
        json={"task_ids": [str(task_id) for task_id in task_ids], **target},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_mixed_accepted_parent_forks_keep_generated_lineage_draft(
    session,
    client,
    users,
    bundle_storage,
    tmp_path,
):
    """Generated drafts and ordinary accepted forks can join a private benchmark."""
    generated = await accepted_parent(
        session, bundle_storage, tmp_path, "generated", generated=True
    )
    ordinary = await accepted_parent(
        session, bundle_storage, tmp_path, "ordinary", generated=False
    )
    body = await _fork(
        client,
        [generated.task_id, ordinary.task_id],
        new_benchmark={
            "name": "Private fork set",
            "domain_keys": ["software_computing"],
            "capability_keys": ["coding_software_maintenance"],
        },
    )
    generated_fork, ordinary_fork = [
        await session.get(Task, UUID(entry["task_id"])) for entry in body["forks"]
    ]
    await session.refresh(generated_fork)
    await session.refresh(ordinary_fork)
    assert generated_fork.state is ReviewState.DRAFT
    assert ordinary_fork.state is ReviewState.ACCEPTED
    assert (
        generated_fork.visibility is ordinary_fork.visibility is TaskVisibility.PRIVATE
    )
    assert generated_fork.forked_from_digest == generated.digest
    assert ordinary_fork.forked_from_digest == ordinary.digest
    origin = await session.get(Skill2EnvTaskOrigin, generated_fork.task_id)
    parent_origin = await session.get(Skill2EnvTaskOrigin, generated.task_id)
    assert origin.generation_id == parent_origin.generation_id
    assert origin.source_task_id == generated.task_id
    assert origin.digest == generated_fork.digest != generated.digest
    assert origin.security_approved_at is None
    assert parent_origin.security_approved_at is not None
    assert await session.get(Skill2EnvTaskOrigin, ordinary_fork.task_id) is None
    members = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask)
            .where(
                CustomBenchmarkTask.benchmark_id
                == UUID(body["benchmark"]["benchmark_id"]),
            )
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    assert [member.task_id for member in members] == [
        generated_fork.task_id,
        ordinary_fork.task_id,
    ]
    assert body["benchmark"]["visibility"] == "private"


@pytest.mark.parametrize("mutation", ["accepted", "public", "share"])
async def test_fresh_generated_fork_still_requires_its_own_approval(
    session,
    client,
    users,
    bundle_storage,
    tmp_path,
    mutation,
):
    """A generated fork refuses acceptance, public visibility and direct shares."""
    parent = await accepted_parent(
        session, bundle_storage, tmp_path, "generated", generated=True
    )
    if mutation == "public":
        parent.provenance = TaskProvenance.BENCHMARK_REFERENCE
        await session.flush()
    body = await _fork(client, [parent.task_id])
    fork_id = UUID(body["forks"][0]["task_id"])
    with pytest.raises(
        DBAPIError, match="Skill2Env publication requires security approval"
    ):
        async with session.begin_nested():
            if mutation == "share":
                session.add(
                    TaskShare(task_id=fork_id, user_id="dev-reviewer", granted_by=OWNER)
                )
            else:
                values = (
                    {"visibility": TaskVisibility.BENCHMARK}
                    if mutation == "public"
                    else {"state": ReviewState.ACCEPTED}
                )
                await session.execute(
                    sa.update(Task).where(Task.task_id == fork_id).values(**values)
                )
            await session.flush()
    fork = await session.get(Task, fork_id)
    await session.refresh(fork)
    assert fork.state is ReviewState.DRAFT
    assert fork.visibility is TaskVisibility.PRIVATE
    assert (
        await session.get(Skill2EnvTaskOrigin, fork_id)
    ).security_approved_at is None
    assert await session.get(TaskShare, (fork_id, "dev-reviewer")) is None
