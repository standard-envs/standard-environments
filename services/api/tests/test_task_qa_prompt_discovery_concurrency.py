"""Import discovery and repository listing serialize with Task QA prompt writes."""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from task_qa_prompt_concurrency_support import (  # noqa: F401 -- pytest fixtures
    saved_prompt_view as saved_prompt_view,
)
from task_qa_prompt_concurrency_support import (
    session as session,
)
from test_prompt_workspaces_api import ORCHESTRATOR, REFERENCE, TEMPLATE
from test_repo_imports_api import repo as repo  # noqa: F401 -- fixture
from test_task_qa_api import qa as qa  # noqa: F401 -- fixture

from ge_api.db.tables import RepoBenchmark, RepoImport, RepoImportTask
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.prompt_workspace_schemas import PromptViewWrite
from ge_api.routers import task_qa_sessions as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import repo_imports, task_qa_proposals
from ge_api.task_qa_schemas import QaContext, QaContextUpdate, QaCreate, QaMessage


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_prompt_discovery_precedes_session_write_locks(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch, operation
):
    """Another transaction can lock the conversation while discovery is paused."""
    benchmark, row, _, principal = saved_prompt_view
    started, release = asyncio.Event(), asyncio.Event()
    original = task_qa_proposals.discover_prompt_files
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )

    async def delayed_listing(*args, **kwargs):
        """Pause the real source discovery before the final context projection."""
        listing = await original(*args, **kwargs)
        started.set()
        await release.wait()
        return listing

    async def mutate():
        """Run the production mutation with a committed independent connection."""
        async with factory() as db:
            if operation == "create":
                result = await routes.start_session(
                    QaCreate(benchmark_id=benchmark),
                    principal,
                    db,
                    api_app.state.github_app,
                    bundle_storage,
                    api_app.state.services,
                    api_app.state.model_catalogs,
                )
            else:
                result = await routes.update_context(
                    UUID(row["session_id"]),
                    QaContextUpdate(
                        expected_revision=row["context_revision"],
                        context=QaContext(
                            editable_paths=row["context"]["editable_paths"],
                        ),
                    ),
                    principal,
                    db,
                    api_app.state.github_app,
                    bundle_storage,
                )
            await db.commit()
            return result

    monkeypatch.setattr(task_qa_proposals, "discover_prompt_files", delayed_listing)
    pending = asyncio.create_task(mutate())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with factory() as db:
            await db.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            if operation == "create":
                await db.execute(sa.text("LOCK TABLE task_qa_sessions IN SHARE MODE"))
            else:
                await db.get_one(
                    TaskQaSession, UUID(row["session_id"]), with_for_update=True
                )
            await db.commit()
        release.set()
        assert isinstance(await asyncio.wait_for(pending, timeout=5), dict)
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("operation", ["create", "update", "send"])
@pytest.mark.parametrize("empty_listing", [False, True])
async def test_prompt_import_switch_after_discovery_requires_reload(
    isolated_engine,
    bundle_storage,
    api_app,
    saved_prompt_view,
    monkeypatch,
    operation,
    empty_listing,
):
    """A final write cannot combine cached files with a newer repository import."""
    benchmark, row, _, principal = saved_prompt_view
    discovered, release = asyncio.Event(), asyncio.Event()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    original_commit, original_listing = (
        AsyncSession.commit,
        task_qa_proposals.prompt_context_files,
    )
    completed_discovery = False

    async def listing(db, *args, **kwargs):
        """Retain import identity even when the authorized listing has no files."""
        nonlocal completed_discovery
        discovery = await original_listing(db, *args, **kwargs)
        completed_discovery = True
        return replace(discovery, files=[]) if empty_listing else discovery

    async with factory() as request_db:

        async def delayed_commit(db):
            """Pause between source discovery and the final independent write phase."""
            await original_commit(db)
            if db is request_db and completed_discovery and not discovered.is_set():
                discovered.set()
                await release.wait()

        async def mutate():
            """Run each production mutation against the cached discovery result."""
            args = (principal, request_db, api_app.state.github_app, bundle_storage)
            if operation == "create":
                return await routes.start_session(
                    QaCreate(benchmark_id=benchmark),
                    *args,
                    api_app.state.services,
                    api_app.state.model_catalogs,
                )
            if operation == "update":
                return await routes.update_context(
                    UUID(row["session_id"]),
                    QaContextUpdate(
                        expected_revision=row["context_revision"],
                        context=QaContext(
                            editable_paths=row["context"]["editable_paths"],
                        ),
                    ),
                    *args,
                )
            return await routes.send_message(
                UUID(row["session_id"]),
                QaMessage(
                    request_id=uuid4(),
                    message="Use current import",
                    context_revision=row["context_revision"],
                ),
                *args,
            )

        monkeypatch.setattr(AsyncSession, "commit", delayed_commit)
        monkeypatch.setattr(task_qa_proposals, "prompt_context_files", listing)
        pending = asyncio.create_task(mutate())
        try:
            await asyncio.wait_for(discovered.wait(), timeout=5)
            async with factory() as db:
                linked = await db.get_one(RepoBenchmark, benchmark)
                current = await db.get_one(RepoImport, linked.import_id)
                imported = RepoImport(
                    source_id=linked.source_id,
                    commit_sha="b" * 40,
                    manifest_path=current.manifest_path,
                    gate_evidence=current.gate_evidence,
                    state="done",
                )
                db.add(imported)
                await db.flush()
                linked.import_id = imported.import_id
                await db.commit()
            release.set()
            with pytest.raises(HTTPException, match="Repository import changed") as exc:
                await asyncio.wait_for(pending, timeout=5)
            assert exc.value.status_code == 409
            await request_db.rollback()
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_prompts_save_finishes_while_qa_lists_repository_files(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch
):
    """Slow prompt IO cannot block a Prompts save, and QA leaves its view alone."""
    benchmark, row, task_id, principal = saved_prompt_view
    listing_started, release_listing = asyncio.Event(), asyncio.Event()
    original = task_qa_proposals.discover_prompt_files
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )

    async def delayed_listing(*args, **kwargs):
        """Hold the source read open after resolving its real authorized listing."""
        available = await original(*args, **kwargs)
        listing_started.set()
        await release_listing.wait()
        return available

    async def save_qa():
        """Project QA's prompt files in its own committed transaction."""
        async with factory() as db:
            stored = await db.get_one(TaskQaSession, UUID(row["session_id"]))
            await task_qa_proposals.prompt_context(
                db,
                bundle_storage,
                principal,
                api_app.state.github_app,
                stored,
                {"editable_paths": [REFERENCE]},
                lock=True,
            )
            await db.commit()

    monkeypatch.setattr(task_qa_proposals, "discover_prompt_files", delayed_listing)
    pending = asyncio.create_task(save_qa())
    try:
        await asyncio.wait_for(listing_started.wait(), timeout=5)
        async with factory() as db:
            await asyncio.wait_for(
                workspace.save_view(
                    db,
                    principal,
                    benchmark,
                    PromptViewWrite(
                        open_paths=[TEMPLATE, ORCHESTRATOR], selected_task_ids=[task_id]
                    ),
                ),
                timeout=2,
            )
            await db.commit()
        release_listing.set()
        await asyncio.wait_for(pending, timeout=5)
        async with factory() as db:
            view = await workspace.read_view(db, principal, benchmark)
            assert view.open_paths == [TEMPLATE, ORCHESTRATOR]
            assert view.selected_task_ids == [task_id]
    finally:
        release_listing.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("operation", ["create", "update", "send"])
@pytest.mark.parametrize("switch", ["finish", "make_current"])
async def test_import_switch_waits_for_qa_projection_commit(
    isolated_engine,
    bundle_storage,
    api_app,
    saved_prompt_view,
    monkeypatch,
    operation,
    switch,
):
    """Import completion and rollback cannot move the import after QA checks it."""
    benchmark, row, _, principal = saved_prompt_view
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        linked = await db.get_one(RepoBenchmark, benchmark)
        current = await db.get_one(RepoImport, linked.import_id)
        imported = RepoImport(
            source_id=linked.source_id,
            commit_sha="b" * 40,
            manifest_path=current.manifest_path,
            gate_evidence=current.gate_evidence,
            state="running" if switch == "finish" else "done",
        )
        db.add(imported)
        await db.flush()
        tasks = await db.scalars(
            sa.select(RepoImportTask).where(
                RepoImportTask.import_id == current.import_id
            )
        )
        for task in tasks:
            db.add(
                RepoImportTask(
                    import_id=imported.import_id,
                    path=task.path,
                    tree_sha=task.tree_sha,
                    state=task.state,
                    task_id=task.task_id,
                    trusted=task.trusted,
                )
            )
        await db.commit()
        source_id, import_id = linked.source_id, imported.import_id
    checked, release, switching = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = task_qa_proposals.prompt_context
    async with factory() as request_db:

        async def paused_projection(db, *args, **kwargs):
            """Pause after final identity and permission checks, before QA writes."""
            result = await original(db, *args, **kwargs)
            if db is request_db:
                checked.set()
                await release.wait()
            return result

        async def mutate():
            """Commit a production QA mutation on its own independent connection."""
            args = (principal, request_db, api_app.state.github_app, bundle_storage)
            if operation == "create":
                result = await routes.start_session(
                    QaCreate(benchmark_id=benchmark),
                    *args,
                    api_app.state.services,
                    api_app.state.model_catalogs,
                )
            elif operation == "update":
                result = await routes.update_context(
                    UUID(row["session_id"]),
                    QaContextUpdate(
                        expected_revision=row["context_revision"],
                        context=QaContext(
                            editable_paths=row["context"]["editable_paths"],
                        ),
                    ),
                    *args,
                )
            else:
                result = await routes.send_message(
                    UUID(row["session_id"]),
                    QaMessage(
                        request_id=uuid4(),
                        message="Use this import",
                        context_revision=row["context_revision"],
                    ),
                    *args,
                )
            await request_db.commit()
            return result

        async def move_import():
            """Use the real import activation path in an independent transaction."""
            async with factory() as db:
                switching.set()
                if switch == "finish":
                    await repo_imports.finish_import(db, import_id)
                else:
                    await repo_imports.make_current(db, principal, source_id, import_id)
                await db.commit()

        monkeypatch.setattr(task_qa_proposals, "prompt_context", paused_projection)
        pending, moving = asyncio.create_task(mutate()), None
        try:
            await asyncio.wait_for(checked.wait(), timeout=5)
            moving = asyncio.create_task(move_import())
            await asyncio.wait_for(switching.wait(), timeout=5)
            finished, _ = await asyncio.wait([moving], timeout=0.25)
            assert not finished, (
                "Repository import moved after QA's final identity check"
            )
            release.set()
            result, _ = await asyncio.wait_for(
                asyncio.gather(pending, moving), timeout=8
            )
            assert (
                result["context"]["editable_paths"] == row["context"]["editable_paths"]
            )
            async with factory() as db:
                assert (
                    await db.get_one(RepoBenchmark, benchmark)
                ).import_id == import_id
        finally:
            release.set()
            tasks = [task for task in (pending, moving) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
