"""Saving an edited private fork mints its next version with no gate and no review."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa

from ge_api.db.tables import CustomBenchmarkTask, Task
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

OWNER = "dev-contributor"
BENCHMARK = {
    "domain_keys": ["software_computing"],
    "capability_keys": ["coding_software_maintenance"],
}


async def _fork(session, client, storage, tmp_path: Path, *, into: int = 0) -> dict:
    """An accepted benchmark task forked by the owner, optionally into benchmarks."""
    parent = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "parent"),
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    await session.flush()
    response = await client.post(
        "/forks",
        json={
            "task_ids": [str(parent.task_id)],
            "new_benchmark": {"name": "first", **BENCHMARK} if into else None,
        },
        headers=as_user(OWNER),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    fork = body["forks"][0]
    benchmarks = [body["benchmark"]["benchmark_id"]] if into else []
    for index in range(1, into):
        created = await client.post(
            "/custom-benchmarks",
            json={"name": f"extra-{index}", **BENCHMARK},
            headers=as_user(OWNER),
        )
        session.add(
            CustomBenchmarkTask(
                benchmark_id=created.json()["benchmark_id"],
                ordinal=0,
                task_id=fork["task_id"],
                task_digest=fork["digest"],
            )
        )
        benchmarks.append(created.json()["benchmark_id"])
    await session.flush()
    return {"task": fork, "benchmarks": benchmarks}


async def _edit(client, task_id: str, content: str, user: str = OWNER) -> dict:
    draft = await client.post(f"/tasks/{task_id}/drafts", headers=as_user(user))
    assert draft.status_code == 200, draft.text
    body = draft.json()
    written = await client.put(
        f"/drafts/{body['draft_id']}/files/instruction.md",
        json={
            "content": content,
            "expected_revision_id": body["current"]["revision_id"],
        },
        headers=as_user(user),
    )
    assert written.status_code == 200, written.text
    return written.json()


async def _save(client, draft: dict, user: str = OWNER):
    return await client.post(
        f"/drafts/{draft['draft_id']}/versions",
        json={"expected_revision_id": draft["current"]["revision_id"]},
        headers=as_user(user),
    )


async def test_saving_mints_the_next_private_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Do it better.\n")

    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text
    new = await session.get(Task, saved.json()["task_id"])
    old = await session.get(Task, forked["task"]["task_id"])
    assert new is not None and old is not None
    await session.refresh(old)
    assert new.version == old.version + 1
    assert old.superseded_by_task_id == new.task_id
    assert new.visibility is TaskVisibility.PRIVATE
    assert new.forked_from_digest == old.forked_from_digest
    # The same state its unedited version had, so it runs on the same lanes.
    assert new.state is ReviewState.ACCEPTED


async def test_saving_moves_every_benchmark_to_the_new_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    forked = await _fork(session, client, bundle_storage, tmp_path, into=2)
    draft = await _edit(client, forked["task"]["task_id"], "Sharper.\n")
    saved = await _save(client, draft)
    assert saved.status_code == 201, saved.text

    members = (
        await session.scalars(
            sa.select(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id.in_(forked["benchmarks"])
            )
        )
    ).all()
    assert len(members) == 2
    assert {str(member.task_id) for member in members} == {saved.json()["task_id"]}
    assert {member.task_digest for member in members} == {saved.json()["digest"]}
    assert {member.ordinal for member in members} == {0}


async def test_only_an_owned_private_task_saves_without_review(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    forked = await _fork(session, client, bundle_storage, tmp_path)
    task = await session.get(Task, forked["task"]["task_id"])
    assert task is not None
    task.visibility = TaskVisibility.SHARED
    await session.flush()
    draft = await _edit(client, forked["task"]["task_id"], "Shared edit.\n")
    refused = await _save(client, draft)
    assert refused.status_code == 409
    assert "private" in refused.json()["detail"]


async def test_a_new_task_draft_still_goes_through_review(client, users) -> None:
    created = await client.post(
        "/drafts",
        json={"org": OWNER, "name": "brand-new", "description": ""},
        headers=as_user(OWNER),
    )
    assert created.status_code in (200, 201), created.text
    refused = await _save(client, created.json())
    assert refused.status_code == 409
    assert "review" in refused.json()["detail"]


async def test_a_stale_revision_is_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "One.\n")
    await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        json={
            "content": "Two.\n",
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(OWNER),
    )
    stale = await _save(client, draft)
    assert stale.status_code == 409


async def test_nobody_else_can_save_it(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    forked = await _fork(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, forked["task"]["task_id"], "Mine.\n")
    stranger = await _save(client, draft, user="dev-reviewer")
    assert stranger.status_code == 404
