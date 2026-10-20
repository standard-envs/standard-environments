"""Prompt picker discovery releases database reads before fetching GitHub data."""

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from task_qa_prompt_concurrency_support import (  # noqa: F401 -- pytest fixtures
    saved_prompt_view as saved_prompt_view,
)
from task_qa_prompt_concurrency_support import (
    session as session,
)
from test_prompt_workspaces_api import ORCHESTRATOR
from test_repo_imports_api import repo as repo  # noqa: F401 -- fixture
from test_task_qa_api import qa as qa  # noqa: F401 -- fixture

from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.prompt_workspace_schemas import PromptPicks
from ge_api.routers import task_qa_sessions as routes
from ge_api.services import prompt_workspaces as workspace


@pytest.mark.parametrize("change", ["set", "clear"])
async def test_prompt_picker_remote_fetch_does_not_block_picks(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch, change
):
    """Committed picks can change while the real GitHub transport is paused."""
    benchmark, row, _, principal = saved_prompt_view
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    github = api_app.state.github_app
    async with factory() as db:
        source = await workspace.prepare_repo_read(db, principal, benchmark)
        await db.commit()
        prepared = await workspace.fetch_repo_read(source, github)
        if change == "clear":
            await workspace.set_picks(
                db,
                bundle_storage,
                principal,
                benchmark,
                github,
                PromptPicks(skills=[], files=[]),
                prepared=prepared,
            )
            await db.commit()
    started, release = asyncio.Event(), asyncio.Event()
    transport = github._client._transport
    original = transport.handler
    transactions = []
    async with factory() as request_db:

        async def paused_transport(request):
            """Pause an actual GitHub request and inspect its request transaction."""
            transactions.append(request_db.in_transaction())
            if not started.is_set():
                started.set()
                await release.wait()
            return original(request)

        monkeypatch.setattr(transport, "handler", paused_transport)
        pending = asyncio.create_task(
            routes.prompts(
                UUID(row["session_id"]),
                principal,
                request_db,
                bundle_storage,
                github,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with factory() as writer:
                await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                if change == "set":
                    await workspace.set_picks(
                        writer,
                        bundle_storage,
                        principal,
                        benchmark,
                        github,
                        PromptPicks(skills=[], files=[]),
                        prepared=prepared,
                    )
                else:
                    await workspace.clear_picks(writer, principal, benchmark)
                await writer.commit()
            release.set()
            result = await asyncio.wait_for(pending, timeout=5)
            assert transactions and not any(transactions)
            assert (ORCHESTRATOR in {item["path"] for item in result}) == (
                change == "clear"
            )
            assert not request_db.in_transaction()
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize(
    ("change", "status"),
    [("context", 409), ("benchmark", 409), ("owner", 404), ("scope", 404)],
)
async def test_prompt_picker_rechecks_conversation_after_remote_fetch(
    isolated_engine,
    bundle_storage,
    api_app,
    saved_prompt_view,
    monkeypatch,
    change,
    status,
):
    """Remote results cannot use a changed or newly unauthorized conversation."""
    _, row, _, principal = saved_prompt_view
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    started, release = asyncio.Event(), asyncio.Event()
    github = api_app.state.github_app
    transport = github._client._transport
    original = transport.handler

    async def paused_transport(request):
        """Keep the production remote fetch pending during a committed scope edit."""
        if not started.is_set():
            started.set()
            await release.wait()
        return original(request)

    monkeypatch.setattr(transport, "handler", paused_transport)
    async with factory() as request_db:
        pending = asyncio.create_task(
            routes.prompts(
                UUID(row["session_id"]),
                principal,
                request_db,
                bundle_storage,
                github,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with factory() as writer:
                await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                current = await writer.get_one(TaskQaSession, UUID(row["session_id"]))
                if change == "context":
                    current.context = {**current.context, "editable_paths": []}
                elif change == "benchmark":
                    current.benchmark_id = None
                elif change == "owner":
                    current.owner_id = "dev-lab"
                else:
                    current.context = {
                        **current.context,
                        "task_ids": [str(uuid4())],
                    }
                await writer.commit()
            release.set()
            with pytest.raises(HTTPException) as exc:
                await asyncio.wait_for(pending, timeout=5)
            assert exc.value.status_code == status
            if status == 409:
                assert "Conversation changed" in exc.value.detail
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
