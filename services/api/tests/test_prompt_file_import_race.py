"""File mutations serialize with actual import completion before using task members."""

import asyncio
from uuid import UUID

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _linked, _put, committed
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_lock_order import session as session
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api.db.tables import PromptWorkspaceDraft, RepoBenchmark, TaskDraft
from ge_api.deps import get_session
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.repo_imports import finish_import, import_task, pending_paths
from ge_api.testing import as_user


@pytest.mark.parametrize("operation", ["save", "discard"])
async def test_file_mutation_fences_import_completion(
    client,
    session,
    users,
    repo,
    bundle_storage,
    api_app,
    isolated_engine,
    monkeypatch,
    operation,
):
    """A removed folder cannot receive an acknowledged edit after import completion."""
    benchmark, source = await _linked(client, repo)
    path = "evals/tasks/alpha/instruction.md"
    assert (
        await _put(client, benchmark, path, b"Original saved edit.\n")
    ).status_code == 200
    other_path = "evals/tasks/beta/instruction.md"
    assert (
        await _put(client, benchmark, other_path, b"Other saved edit.\n")
    ).status_code == 200
    original_links = {
        row.path: (row.task_id, row.draft_id)
        for row in await session.scalars(sa.select(PromptWorkspaceDraft))
    }
    original_revisions = {
        row.draft_id: row.current_revision_id
        for row in await session.scalars(sa.select(TaskDraft))
    }
    old_import = (await session.get_one(RepoBenchmark, UUID(benchmark))).import_id
    await session.commit()
    del repo.folders["evals/tasks/alpha"]
    repo.install(committed(repo))

    async def stage(import_id):
        """Stage real task activities, leaving production completion independent."""
        for folder in await pending_paths(session, import_id):
            await import_task(
                session, bundle_storage, api_app.state.github_app, import_id, folder
            )
        await session.commit()

    monkeypatch.setattr(api_app.state, "repo_import_starter", stage)
    response = await _import(client, source)
    assert response.status_code == 202, response.text
    next_import = UUID(response.json()["import_id"])
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    reached, finishing, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = workspace.instruction_location
    blocked = False

    async with factory() as importer, factory() as observer:
        pid = await importer.scalar(sa.text("select pg_backend_pid()"))

        async def declaration(*args, **kwargs):
            """Complete declaration before allowing the real import to race mutation."""
            nonlocal blocked
            result = await original(*args, **kwargs)
            assert result is not None
            reached.set()
            await finishing.wait()
            while not finished.is_set():
                if await observer.scalar(
                    sa.text("select pg_blocking_pids(:pid)"), {"pid": pid}
                ):
                    blocked = True
                    break
                await asyncio.sleep(0)
            return result

        async def complete():
            """Run real source-row locking and benchmark membership replacement."""
            finishing.set()
            await finish_import(importer, next_import)
            await importer.commit()
            finished.set()

        monkeypatch.setattr(workspace, "instruction_location", declaration)
        mutation = asyncio.create_task(
            _put(client, benchmark, path, b"Concurrent saved edit.\n")
            if operation == "save"
            else client.delete(_files(benchmark, path), headers=as_user(OWNER))
        )
        completion = None
        try:
            await asyncio.wait_for(reached.wait(), 10)
            completion = asyncio.create_task(complete())
            response = await asyncio.wait_for(mutation, 15)
            await asyncio.wait_for(completion, 10)
        finally:
            for task in (mutation, completion):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    assert response.status_code == (200 if operation == "save" else 204), response.text
    async with factory() as check:
        assert (
            await check.get_one(RepoBenchmark, UUID(benchmark))
        ).import_id == next_import
        rows = list(await check.scalars(sa.select(PromptWorkspaceDraft)))
        links = {row.path: (row.task_id, row.draft_id) for row in rows}
        assert links["evals/tasks/beta"] == original_links["evals/tasks/beta"]
        beta = await check.get_one(TaskDraft, links["evals/tasks/beta"][1])
        assert beta.current_revision_id == original_revisions[beta.draft_id]
        if operation == "save":
            assert links == original_links
            draft = await check.get_one(TaskDraft, links["evals/tasks/alpha"][1])
            assert draft.current_revision_id != original_revisions[draft.draft_id]
            opened = await client.get(
                f"/drafts/{draft.draft_id}/files/instruction.md", headers=as_user(OWNER)
            )
            assert opened.status_code == 200, opened.text
            assert opened.json()["content"] == "Concurrent saved edit.\n"
        else:
            assert set(links) == {"evals/tasks/beta"}
    assert old_import != next_import
    assert blocked, (
        "Import completed before an acknowledged mutation using the old import"
    )
