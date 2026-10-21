"""Listings admit stale workspace migrations before reading or changing draft state."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _linked, _listing, _picks, _put, committed
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_instruction_saves_api import FOLDER, STEPS, _step_instructions
from test_prompt_lock_order import session as session
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api import prompt_listing_limits as limits
from ge_api.db.tables import (
    DraftRevision,
    PromptWorkspace,
    PromptWorkspaceDraft,
    RepoBenchmark,
    RepoImportTask,
    Task,
    TaskDraft,
)
from ge_api.deps import get_session
from ge_api.services import prompt_workspaces as workspace
from ge_core.bundle import bundle_entries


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
@pytest.mark.parametrize("capacity", ["members", "bytes", "drafts", "shared"])
async def test_listing_capacity_refuses_before_unbounded_rebase_reads(
    client,
    session,
    isolated_engine,
    api_app,
    stale_prompt_workspace,
    bundle_storage,
    repo,
    monkeypatch,
    capacity,
    operation,
):
    """Refused requests retain import links and exact draft rows and pointers."""
    benchmark, workspace_id, old_import, retained, revisions = stale_prompt_workspace
    allowance = 1
    if capacity == "drafts":
        link = await session.get_one(RepoBenchmark, UUID(benchmark))
        del repo.folders["evals/tasks/beta"]
        repo.install(committed(repo))
        response = await _import(client, str(link.source_id))
        assert response.status_code == 202, response.text
        await session.commit()
    elif capacity == "shared":
        draft = await session.get_one(TaskDraft, retained[FOLDER][1])
        old_task = await session.get_one(Task, draft.base_task_id)
        old_revision = await session.get_one(DraftRevision, revisions[draft.draft_id])
        link = await session.get_one(
            RepoBenchmark, UUID(benchmark), populate_existing=True
        )
        member = await session.get_one(RepoImportTask, (link.import_id, FOLDER))
        new_task = await session.get_one(Task, member.task_id)
        digests = {
            old_task.archive_digest,
            old_revision.manifest_digest,
            new_task.archive_digest,
        }
        configs = {
            entry.digest
            for digest in digests
            for entry in await bundle_entries(bundle_storage, digest)
            if entry.path == "task.toml"
        }
        allowance += sum(
            [
                len(await bundle_storage.get_prefix(digest, 16 * 1024 * 1024 + 1))
                for digest in digests | configs
            ]
        )
        await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    original_read, original_rebase = bundle_storage.get_prefix, workspace._rebase_draft
    transferred, rebases, completed = [], [], []

    async def read(key, cap):
        """Count actual transfers made by the request transaction."""
        raw = await original_read(key, cap)
        transferred.append(len(raw))
        return raw

    async def rebase(*args, **kwargs):
        """Observe real migrations without replacing their behavior."""
        path = args[4].path
        rebases.append(path)
        result = await original_rebase(*args, **kwargs)
        completed.append(path)
        return result

    monkeypatch.setattr(bundle_storage, "get_prefix", read)
    monkeypatch.setattr(workspace, "_rebase_draft", rebase)
    if capacity in {"members", "drafts"}:
        monkeypatch.setattr(limits, "MAX_TASK_MANIFESTS", 1)
    else:
        monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", allowance)
    response = (
        await _listing(client, benchmark, OWNER)
        if operation == "listing"
        else await _picks(client, benchmark, {"skills": [], "files": []})
    )
    assert response.status_code == 409, response.text
    assert "capacity" in response.json()["detail"]
    if capacity in {"members", "drafts"}:
        assert rebases == []
        assert transferred == []
    elif capacity == "bytes":
        assert sum(transferred) <= 1
    else:
        assert completed == [FOLDER]
    async with factory() as check:
        row = await check.get_one(PromptWorkspace, workspace_id)
        assert row.import_id == old_import
        actual = {
            draft.path: (draft.task_id, draft.draft_id)
            for draft in await check.scalars(
                sa.select(PromptWorkspaceDraft).where(
                    PromptWorkspaceDraft.workspace_id == workspace_id
                )
            )
        }
        assert actual == retained
        actual_revisions = {
            draft.draft_id: draft.current_revision_id
            for draft in await check.scalars(sa.select(TaskDraft))
        }
        assert actual_revisions == revisions
