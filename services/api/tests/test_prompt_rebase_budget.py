"""Listings migrate all stale drafts and roll back on unreadable stored objects."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _linked, _listing, _picks, _put, committed
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_instruction_saves_api import FOLDER, STEPS, _step_instructions
from test_prompt_lock_order import session as session
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api.db.tables import (
    PromptWorkspace,
    PromptWorkspaceDraft,
    RepoBenchmark,
    RepoImportTask,
    Task,
    TaskDraft,
)
from ge_api.deps import get_session
from ge_api.services import prompt_workspaces as workspace
from ge_api.testing import as_user


@pytest.fixture
async def stale_prompt_workspace(client, session, users, repo):
    """Retain two real step drafts after a new import moves both member versions."""
    _step_instructions(repo, with_root=False)
    benchmark, source = await _linked(client, repo, manifest=None)
    for folder in repo.folders:
        saved = await _put(
            client, benchmark, f"{folder}/{STEPS[0]}", b"Keep my step edit.\n"
        )
        assert saved.status_code == 200, saved.text
    row = await session.scalar(
        sa.select(PromptWorkspace).where(
            PromptWorkspace.benchmark_id == UUID(benchmark)
        )
    )
    old_import = row.import_id
    drafts = list(
        await session.scalars(
            sa.select(PromptWorkspaceDraft).where(
                PromptWorkspaceDraft.workspace_id == row.workspace_id
            )
        )
    )
    retained = {draft.path: (draft.task_id, draft.draft_id) for draft in drafts}
    revisions = {
        draft.draft_id: draft.current_revision_id
        for draft in await session.scalars(sa.select(TaskDraft))
    }
    await session.commit()
    for folder in repo.folders.values():
        (folder / STEPS[1]).write_text("Updated committed report step.\n")
    repo.install(committed(repo))
    response = await _import(client, source)
    assert response.status_code == 202, response.text
    await session.commit()
    return benchmark, row.workspace_id, old_import, retained, revisions


@pytest.mark.parametrize("operation", ["listing", "picks"])
@pytest.mark.parametrize("scenario", ["both", "removed", "corrupt-later"])
async def test_listing_migrates_complete_workspace_or_rolls_back_integrity_failure(
    client,
    session,
    isolated_engine,
    api_app,
    stale_prompt_workspace,
    bundle_storage,
    repo,
    monkeypatch,
    scenario,
    operation,
):
    """Migrate every surviving edit; a later corrupt manifest retains all old links."""
    benchmark, workspace_id, old_import, retained, revisions = stale_prompt_workspace
    beta = "evals/tasks/beta"
    if scenario == "removed":
        link = await session.get_one(RepoBenchmark, UUID(benchmark))
        del repo.folders[beta]
        repo.install(committed(repo))
        imported = await _import(client, str(link.source_id))
        assert imported.status_code == 202, imported.text
        await session.commit()
    old_beta = await session.get_one(Task, retained[beta][0])
    corrupt_digest = old_beta.archive_digest
    link = await session.get_one(RepoBenchmark, UUID(benchmark), populate_existing=True)
    current_import = link.import_id
    expected = {
        member.path: member.task_id
        for member in await session.scalars(
            sa.select(RepoImportTask).where(RepoImportTask.import_id == current_import)
        )
        if member.task_id is not None
    }
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    original_read, original_rebase = bundle_storage.get_prefix, workspace._rebase_draft
    completed, corrupted = [], []

    async def read(key, cap):
        """Return a corrupt later object's bytes through the real verified reader."""
        raw = await original_read(key, cap)
        if scenario == "corrupt-later" and key == corrupt_digest:
            corrupted.append(key)
            return raw + b" "
        return raw

    async def rebase(*args, **kwargs):
        """Observe completed migrations without replacing their behavior."""
        path = args[4].path
        result = await original_rebase(*args, **kwargs)
        completed.append(path)
        return result

    monkeypatch.setattr(bundle_storage, "get_prefix", read)
    monkeypatch.setattr(workspace, "_rebase_draft", rebase)
    response = (
        await _listing(client, benchmark, OWNER)
        if operation == "listing"
        else await _picks(client, benchmark, {"skills": [], "files": []})
    )
    if scenario == "corrupt-later":
        assert response.status_code == 409, response.text
        assert "content address" in response.json()["detail"]
        assert set(response.json()) == {"detail"}
        assert completed == [FOLDER]
        assert corrupted
    else:
        assert response.status_code == 200, response.text
        assert completed == sorted(retained)
        listing = (
            response if operation == "listing" else await _listing(client, benchmark)
        )
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert body["rebase_conflict"] is None
        assert {task["folder"]: task["task_id"] for task in body["tasks"]} == {
            path: str(task_id) for path, task_id in expected.items()
        }
        for path in expected:
            edited = await client.get(
                _files(benchmark, f"{path}/{STEPS[0]}"), headers=as_user(OWNER)
            )
            assert edited.status_code == 200, edited.text
            assert edited.text == "Keep my step edit.\n"
    async with factory() as check:
        row = await check.get_one(PromptWorkspace, workspace_id)
        actual = {
            draft.path: (draft.task_id, draft.draft_id)
            for draft in await check.scalars(
                sa.select(PromptWorkspaceDraft).where(
                    PromptWorkspaceDraft.workspace_id == workspace_id
                )
            )
        }
        if scenario == "corrupt-later":
            assert row.import_id == old_import
            assert actual == retained
        else:
            assert row.import_id == current_import
            assert {path: task_id for path, (task_id, _) in actual.items()} == expected
            assert all(actual[path] != retained[path] for path in actual)
        assert {
            draft.draft_id: draft.current_revision_id
            for draft in await check.scalars(
                sa.select(TaskDraft).where(TaskDraft.draft_id.in_(revisions))
            )
        } == revisions
