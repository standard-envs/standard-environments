"""Deleted declared collection instructions can be restored without losing edits."""

from uuid import UUID, uuid4

import pytest
from custom_benchmarks_api_support import BODY, _create
from test_new_task_authoring import SCHEMA_DIGEST
from test_plugin_runs_api import ADMIN
from test_prompt_lock_order import session as session
from test_task_qa_api import message, runtime
from test_task_qa_api import qa as qa

from ge_api.db.tables import Task, TaskDraft
from ge_api.services.authoring import _stored_harbor_digest, create_or_resume_draft
from ge_api.services.task_qa import digest
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role

STEP = "steps/review/instruction.md"


@pytest.fixture(params=[False, True], ids=["my-tasks", "collection"])
async def deleted_step(request, client, session, qa, bundle_storage, tmp_path):
    """Delete a published declared step through the supported compile endpoint."""
    task = await session.get_one(Task, UUID(qa[1]["task_ids"][0]))
    root = tmp_path / task.name
    config = root / "task.toml"
    config.write_text(
        f'[task]\nname = "{task.org}/{task.name}"\n\n[[steps]]\nname = "review"\n'
    )
    step = root / STEP
    step.parent.mkdir(parents=True)
    step.write_text("Original review.\n")
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    task.digest = await _stored_harbor_digest(bundle_storage, task.archive_digest)
    await session.commit()
    benchmark = None
    if request.param:
        benchmark = (
            await _create(
                client,
                {
                    **BODY,
                    "tasks": [{"task_id": str(task.task_id), "digest": task.digest}],
                },
                user=ADMIN,
            )
        )["benchmark_id"]
    path = f"{task.task_id}/{STEP}"
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark,
            "context": {"task_ids": [str(task.task_id)], "editable_paths": [path]},
        },
    )
    assert created.status_code == 201, created.text
    draft = await create_or_resume_draft(
        session,
        bundle_storage,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        task.task_id,
    )
    await session.commit()
    removed = await client.post(
        f"/drafts/{draft.draft_id}/compile",
        headers=as_user(ADMIN),
        json={
            "expected_revision_id": str(draft.current_revision_id),
            "schema_digest": SCHEMA_DIGEST,
            "file_mutations": [{"op": "delete", "path": STEP}],
        },
    )
    assert removed.status_code == 200, removed.text
    revision = removed.json()["draft"]["current"]["revision_id"]
    return created.json(), path, draft.draft_id, revision


@pytest.mark.parametrize("intervening", [None, "proposal", "approval"])
async def test_deleted_collection_step_read_propose_and_restore(
    client, session, deleted_step, intervening
):
    """The empty snapshot restores normally but never overwrites an intervening edit."""
    row, path, draft_id, revision = deleted_step
    listing = await client.get(
        f"/task-qa/sessions/{row['session_id']}/prompts", headers=as_user(ADMIN)
    )
    assert listing.status_code == 200, listing.text
    assert [item["path"] for item in listing.json()] == [path]
    turn, _ = await message(client, row)
    route, headers = await runtime(session, row)
    assert (await client.post(route + "/next", headers=headers)).status_code == 200

    async def tool(name, arguments):
        """Run the capability-authenticated prompt tool in its real transaction."""
        return await client.post(
            route + "/tools",
            headers=headers,
            json={"turn_id": turn["turn_id"], "name": name, "arguments": arguments},
        )

    refused = await tool("read_prompt", {"path": path.replace("review", "undeclared")})
    assert refused.status_code == 422, refused.text
    assert (
        await client.get(
            f"/task-qa/sessions/{row['session_id']}/prompts",
            headers=as_user("dev-contributor"),
        )
    ).status_code == 404
    opened = await tool("read_prompt", {"path": path})
    assert opened.status_code == 200, opened.text
    assert opened.json()["content"] == ""
    assert opened.json()["digest"] == digest(b"")
    draft = await session.get_one(TaskDraft, draft_id, populate_existing=True)
    assert str(draft.current_revision_id) == revision

    async def manual_edit():
        """Advance the real draft before the next digest comparison."""
        edited = await client.put(
            f"/drafts/{draft_id}/files/{STEP}",
            headers=as_user(ADMIN),
            json={"content": "Other tab edit.\n", "expected_revision_id": revision},
        )
        assert edited.status_code == 200, edited.text
        return edited.json()["current"]["revision_id"]

    if intervening == "proposal":
        revision = await manual_edit()
    proposed = await tool(
        "prepare_proposal",
        {
            "request_id": str(uuid4()),
            "rationale": "Restore the selected review instruction",
            "changes": [
                {"path": path, "base_digest": digest(b""), "content": "Restored.\n"}
            ],
        },
    )
    if intervening == "proposal":
        assert proposed.status_code == 409, proposed.text
    else:
        assert proposed.status_code == 200, proposed.text
        if intervening == "approval":
            revision = await manual_edit()
        approved = await client.post(
            f"/task-qa/sessions/{row['session_id']}/proposals/"
            f"{proposed.json()['proposal_id']}/approve",
            headers=as_user(ADMIN),
        )
        assert approved.status_code == (409 if intervening else 200), approved.text
        if intervening is None:
            revision = approved.json()["result"]["applied"][0]["revision_id"]
    current = await client.get(
        f"/drafts/{draft_id}/files/{STEP}", headers=as_user(ADMIN)
    )
    assert current.status_code == 200, current.text
    assert current.json()["content"] == (
        "Other tab edit.\n" if intervening else "Restored.\n"
    )
    await session.refresh(draft)
    assert str(draft.current_revision_id) == revision
