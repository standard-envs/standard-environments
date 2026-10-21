"""Current unlisted instruction recovery preserves all paths and exact draft state."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _listing, _put
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_plugin_runs_api import ADMIN
from test_prompt_instruction_saves_api import FOLDER, STEPS, _saved_legacy_instruction
from test_prompt_lock_order import session as session
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.db.tables import PromptWorkspace, PromptWorkspaceDraft, TaskDraft
from ge_api.deps import get_session
from ge_api.services.authoring import delete_draft_file
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("deleted", [False, True])
async def test_current_unlisted_instruction_projection_is_complete_and_read_only(
    client,
    session,
    users,
    repo,
    bundle_storage,
    api_app,
    isolated_engine,
    monkeypatch,
    deleted,
):
    """Return declared and legacy paths together, preserving exact draft state."""
    relative = 'steps/é"legacy/instruction.md'
    legacy = repo.folders[FOLDER] / relative
    legacy.parent.mkdir(parents=True)
    legacy.write_text("Original undeclared step.\n")
    benchmark, root_path, draft_id = await _saved_legacy_instruction(
        client, session, bundle_storage, repo, "instruction.md"
    )
    saved = await _put(
        client, benchmark, f"evals/tasks/beta/{STEPS[0]}", b"Other declared edit.\n"
    )
    assert saved.status_code == 200, saved.text
    draft = await session.get_one(TaskDraft, draft_id, populate_existing=True)
    if deleted:
        await delete_draft_file(
            session,
            bundle_storage,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            draft_id,
            relative,
            expected_revision=draft.current_revision_id,
        )
        await session.commit()
    else:
        response = await client.put(
            f"/drafts/{draft_id}/files/{relative}",
            headers=as_user(ADMIN),
            json={
                "content": "Changed undeclared step.\n",
                "expected_revision_id": str(draft.current_revision_id),
            },
        )
        assert response.status_code == 200, response.text
    draft = await session.get_one(TaskDraft, draft_id, populate_existing=True)
    ordinary = await client.put(
        f"/drafts/{draft_id}/files/tests/notes.md",
        headers=as_user(ADMIN),
        json={
            "content": "Keep this ordinary change.\n",
            "expected_revision_id": str(draft.current_revision_id),
        },
    )
    assert ordinary.status_code == 200, ordinary.text
    original = await _listing(client, benchmark)
    assert original.status_code == 200, original.text
    body = original.json()
    paths = [root_path, f"{FOLDER}/{relative}"]
    assert [file["path"] for file in body["unlisted"]] == paths
    assert all(file["instruction_recovery"] for file in body["unlisted"])
    step = body["unlisted"][1]
    assert step["edited"] is True
    assert (step["size"], step["digest"] is None) == (
        (0, True) if deleted else (len(b"Changed undeclared step.\n"), False)
    )
    alpha = next(task for task in body["tasks"] if task["folder"] == FOLDER)
    assert "tests/notes.md" in alpha["other_changes"]
    assert not set(paths).intersection(alpha["instruction_paths"])
    workspace = await session.scalar(
        sa.select(PromptWorkspace).where(
            PromptWorkspace.benchmark_id == UUID(benchmark)
        )
    )
    before_import = workspace.import_id
    before_links = {
        row.path: (row.task_id, row.draft_id)
        for row in await session.scalars(sa.select(PromptWorkspaceDraft))
    }
    before_revisions = {
        row.draft_id: row.current_revision_id
        for row in await session.scalars(sa.select(TaskDraft))
    }
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    response = await _listing(client, benchmark)
    assert response.status_code == 200, response.text
    assert response.json() == body
    async with factory() as check:
        assert (
            await check.get_one(PromptWorkspace, workspace.workspace_id)
        ).import_id == before_import
        assert {
            row.path: (row.task_id, row.draft_id)
            for row in await check.scalars(sa.select(PromptWorkspaceDraft))
        } == before_links
        assert {
            row.draft_id: row.current_revision_id
            for row in await check.scalars(sa.select(TaskDraft))
        } == before_revisions
