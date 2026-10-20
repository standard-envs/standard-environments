"""Committed independent transactions preserve shared Prompts and QA selections."""

import asyncio
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    REFERENCE,
    TEMPLATE,
    _linked,
    _listing,
    _put,
    _view,
)
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_selection import conversation
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.prompt_workspace_schemas import PromptViewWrite
from ge_api.routers import task_qa as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import task_qa_proposals
from ge_api.task_qa_schemas import QaContext, QaContextUpdate, QaMessage
from ge_core.ports.identity import Principal, Role


@pytest.fixture
async def session(isolated_engine):
    """Commit setup in a disposable physical database visible to other connections."""
    async with AsyncSession(
        isolated_engine, expire_on_commit=False, autoflush=False
    ) as db:
        yield db


@pytest.fixture
async def saved_prompt_view(client, session, qa, repo):
    """Create a repository conversation and committed initial Prompts selection."""
    benchmark, _ = await _linked(client, repo)
    listing = (await _listing(client, benchmark, ADMIN)).json()
    task_id = listing["tasks"][0]["task_id"]
    saved = await _view(
        client, benchmark, {"open_paths": [TEMPLATE, ORCHESTRATOR]}, ADMIN
    )
    assert saved.status_code == 200, saved.text
    row = await conversation(client, benchmark)
    await session.commit()
    return (
        UUID(benchmark),
        row,
        UUID(task_id),
        Principal(user_id=ADMIN, role=Role.ADMIN),
    )


async def test_prompts_save_finishes_while_qa_lists_repository_files(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch
):
    """Slow prompt IO cannot block a Prompts save, whose bulk tasks QA must retain."""
    benchmark, row, task_id, principal = saved_prompt_view
    listing_started, release_listing = asyncio.Event(), asyncio.Event()
    original = task_qa_proposals.editable_prompts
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
        """Save QA's narrowed prompt choices in its own committed transaction."""
        async with factory() as db:
            stored = await db.get_one(TaskQaSession, UUID(row["session_id"]))
            await task_qa_proposals.prompt_context(
                db,
                bundle_storage,
                principal,
                api_app.state.github_app,
                stored,
                {"editable_paths": [REFERENCE], "prompt_selection": [ORCHESTRATOR]},
                save=True,
            )
            await db.commit()

    monkeypatch.setattr(task_qa_proposals, "editable_prompts", delayed_listing)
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
            assert view.open_paths == [TEMPLATE, REFERENCE]
            assert view.selected_task_ids == [task_id]
    finally:
        release_listing.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_qa_reads_view_after_concurrent_prompts_transaction_commits(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch
):
    """QA's partial save retains a concurrent Prompts template and bulk-task change."""
    benchmark, row, task_id, principal = saved_prompt_view
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    qa_waiting = asyncio.Event()
    original_lock = workspace.lock_view
    async with factory() as prompts_db, factory() as qa_db:
        stored = await qa_db.get_one(TaskQaSession, UUID(row["session_id"]))
        available = await task_qa_proposals.editable_prompts(
            qa_db,
            bundle_storage,
            principal,
            api_app.state.github_app,
            stored,
            row["context"],
        )

        async def observed_lock(db, *args):
            """Signal QA's real lock attempt so the Prompts commit overlaps it."""
            if db is qa_db:
                qa_waiting.set()
            await original_lock(db, *args)

        async def save_qa():
            """Merge narrowed QA prompts only after the current view is serialized."""
            await task_qa_proposals.prompt_context(
                qa_db,
                bundle_storage,
                principal,
                api_app.state.github_app,
                stored,
                {"editable_paths": [REFERENCE], "prompt_selection": [ORCHESTRATOR]},
                save=True,
                available=available,
            )
            await qa_db.commit()

        await workspace.save_view(
            prompts_db,
            principal,
            benchmark,
            PromptViewWrite(open_paths=[ORCHESTRATOR], selected_task_ids=[task_id]),
        )
        monkeypatch.setattr(workspace, "lock_view", observed_lock)
        pending = asyncio.create_task(save_qa())
        try:
            await asyncio.wait_for(qa_waiting.wait(), timeout=5)
            await prompts_db.commit()
            await asyncio.wait_for(pending, timeout=5)
            async with factory() as db:
                view = await workspace.read_view(db, principal, benchmark)
                assert view.open_paths == [REFERENCE]
                assert view.selected_task_ids == [task_id]
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("operation", ["send", "restore"])
@pytest.mark.parametrize("writer", ["update", "approval"])
async def test_prompt_projection_releases_workspace_before_session_lock(
    client,
    session,
    isolated_engine,
    bundle_storage,
    api_app,
    saved_prompt_view,
    monkeypatch,
    operation,
    writer,
):
    """Projection cannot deadlock a real update or approval holding the chat lock."""
    benchmark, row, _, principal = saved_prompt_view
    edited = await _put(
        client, str(benchmark), ORCHESTRATOR, b"# Existing workspace edit.\n"
    )
    assert edited.status_code == 200, edited.text
    await session.commit()
    session_id = UUID(row["session_id"])
    proposal_id = None
    if writer == "approval":
        turn, route, headers, value = await read_selected(
            client, session, row, ORCHESTRATOR
        )
        prepared = await client.post(
            route + "/tools",
            headers=headers,
            json={
                "turn_id": turn["turn_id"],
                "name": "prepare_proposal",
                "arguments": {
                    "request_id": str(uuid4()),
                    "rationale": "Clarify prompt",
                    "changes": [
                        {
                            "path": ORCHESTRATOR,
                            "base_digest": value["digest"],
                            "content": "# Review the current diff carefully.\n",
                        }
                    ],
                },
            },
        )
        assert prepared.status_code == 200, prepared.text
        proposal_id = UUID(prepared.json()["proposal_id"])
        stored_turn = await session.get_one(TaskQaTurn, UUID(turn["turn_id"]))
        stored_turn.status = "completed"
        await session.commit()

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    projected, release_projection, writer_waiting = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    original_context = task_qa_proposals.prompt_context
    async with factory() as projection_db, factory() as writer_db:

        async def delayed_projection(db, *args, **kwargs):
            """Pause after the real workspace lock and projection have completed."""
            context = await original_context(db, *args, **kwargs)
            if db is projection_db:
                projected.set()
                await release_projection.wait()
            return context

        async def project():
            """Run the production router in an independently committed request."""
            if operation == "restore":
                result = await routes.read_session(
                    session_id,
                    principal,
                    projection_db,
                    api_app.state.github_app,
                    bundle_storage,
                )
            else:
                result = await routes.send_message(
                    session_id,
                    QaMessage(
                        request_id=uuid4(),
                        message="Discuss current prompts",
                        context_revision=row["context_revision"],
                    ),
                    principal,
                    projection_db,
                    api_app.state.github_app,
                    bundle_storage,
                )
            await projection_db.commit()
            return result

        async def write():
            """Keep the router's session-first lock while entering prompt writes."""
            await writer_db.get_one(TaskQaSession, session_id, with_for_update=True)
            writer_waiting.set()
            if writer == "update":
                await routes.update_context(
                    session_id,
                    QaContextUpdate(
                        expected_revision=row["context_revision"],
                        context=QaContext(
                            editable_paths=row["context"]["editable_paths"],
                            prompt_selection=row["context"]["prompt_selection"],
                        ),
                    ),
                    principal,
                    writer_db,
                    api_app.state.github_app,
                    bundle_storage,
                )
            else:
                assert proposal_id is not None
                await routes.approve(
                    session_id,
                    proposal_id,
                    principal,
                    writer_db,
                    bundle_storage,
                    api_app.state.github_app,
                )
            await writer_db.commit()

        monkeypatch.setattr(task_qa_proposals, "prompt_context", delayed_projection)
        pending = asyncio.create_task(project())
        writing = None
        try:
            await asyncio.wait_for(projected.wait(), timeout=5)
            writing = asyncio.create_task(write())
            await asyncio.wait_for(writer_waiting.wait(), timeout=5)
            release_projection.set()
            results = await asyncio.wait_for(
                asyncio.gather(pending, writing, return_exceptions=True), timeout=8
            )
            assert results[1] is None, repr(results[1])
            result = results[0]
            if operation == "send" and writer == "update":
                assert isinstance(result, HTTPException), repr(result)
                assert result.status_code == 409
            else:
                assert isinstance(result, dict), repr(result)
                if operation == "restore" and writer == "update":
                    assert result["context_revision"] == row["context_revision"] + 1
        finally:
            release_projection.set()
            tasks = [task for task in (pending, writing) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
