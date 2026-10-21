"""Listing and real import completion serialize before choosing migration members."""

import asyncio
from uuid import UUID

import sqlalchemy as sa
from prompt_workspace_helpers import _listing, committed
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_plugin_runs_api import ADMIN
from test_prompt_instruction_saves_api import FOLDER, STEPS
from test_prompt_lock_order import session as session
from test_prompt_rebase_budget import stale_prompt_workspace as stale_prompt_workspace
from test_repo_imports_api import _import
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.db.tables import PromptWorkspace, PromptWorkspaceDraft, RepoBenchmark
from ge_api.deps import get_session
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.repo_imports import finish_import, import_task, pending_paths
from ge_api.testing import as_user


async def test_listing_holds_import_rows_through_members_and_draft_migration(
    client,
    session,
    stale_prompt_workspace,
    repo,
    bundle_storage,
    api_app,
    isolated_engine,
    monkeypatch,
):
    """Import completion cannot replace membership beneath a captured listing base."""
    benchmark, workspace_id, old_import, retained, _ = stale_prompt_workspace
    link = await session.get_one(RepoBenchmark, UUID(benchmark))
    listing_import = link.import_id
    source_id = link.source_id
    await session.commit()
    for folder in repo.folders.values():
        (folder / STEPS[1]).write_text("Third imported report step.\n")
    repo.install(committed(repo))

    async def stage_import(import_id):
        """Perform real per-folder import work but leave completion for its worker."""
        for path in await pending_paths(session, import_id):
            async with session.begin_nested():
                await import_task(
                    session, bundle_storage, api_app.state.github_app, import_id, path
                )
        await session.commit()

    monkeypatch.setattr(api_app.state, "repo_import_starter", stage_import)
    imported = await _import(client, str(source_id))
    assert imported.status_code == 202, imported.text
    next_import = UUID(imported.json()["import_id"])
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    reached, finishing, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = workspace.listed_task_rows
    blocked = False

    async with factory() as importer, factory() as observer:
        worker_pid = await importer.scalar(sa.text("select pg_backend_pid()"))

        async def migrate_members(db, base):
            """Wait for completion or a proven row-lock wait before reading members."""
            nonlocal blocked
            assert base.imported.import_id == listing_import
            reached.set()
            await finishing.wait()
            while not finished.is_set():
                blockers = await observer.scalar(
                    sa.text("select pg_blocking_pids(:pid)"), {"pid": worker_pid}
                )
                if blockers:
                    blocked = True
                    break
                await asyncio.sleep(0)
            return await original(db, base)

        async def complete():
            """Use the production completion transaction and real membership writes."""
            finishing.set()
            await finish_import(importer, next_import)
            await importer.commit()
            finished.set()

        monkeypatch.setattr(workspace, "listed_task_rows", migrate_members)
        listing = asyncio.create_task(_listing(client, benchmark))
        completion = None
        try:
            await asyncio.wait_for(reached.wait(), 10)
            completion = asyncio.create_task(complete())
            response = await asyncio.wait_for(listing, 15)
            await asyncio.wait_for(completion, 10)
        finally:
            for pending in (listing, completion):
                if pending is not None and not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
    # Per-task imports already superseded B: migration refuses until C completes.
    assert response.status_code == 409, response.text
    assert "current immutable task version" in response.text
    assert blocked
    async with factory() as check:
        current = await check.get_one(RepoBenchmark, UUID(benchmark))
        assert current.import_id == next_import
        migrated = await check.get_one(PromptWorkspace, workspace_id)
        assert migrated.import_id == old_import
        rows = list(
            await check.scalars(
                sa.select(PromptWorkspaceDraft).where(
                    PromptWorkspaceDraft.workspace_id == workspace_id
                )
            )
        )
        assert {row.path for row in rows} == set(retained)
        assert all((row.task_id, row.draft_id) == retained[row.path] for row in rows)
    monkeypatch.setattr(workspace, "listed_task_rows", original)
    refreshed = await _listing(client, benchmark)
    assert refreshed.status_code == 200, refreshed.text
    alpha = next(task for task in refreshed.json()["tasks"] if task["folder"] == FOLDER)
    opened = await client.get(
        f"/drafts/{alpha['draft_id']}/files/{STEPS[0]}",
        headers=as_user(ADMIN),
    )
    assert (
        opened.status_code == 200 and opened.json()["content"] == "Keep my step edit.\n"
    )
