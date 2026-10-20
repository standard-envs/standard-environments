"""Comparison preparation detaches repository reads before its existing overlay flow."""

import asyncio
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from task_qa_prompt_concurrency_support import saved_prompt_view as saved_prompt_view
from task_qa_prompt_concurrency_support import session as session
from test_plugin_runs_api import ADMIN
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_approval_discovery import approval_candidate as approval_candidate

from ge_api.db.tables import PromptWorkspace, RepoBenchmark, RepoSource
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
from ge_api.routers import task_qa_sessions as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.testing import as_user


@pytest.fixture
async def approved_prompt(client, session, approval_candidate):
    """Apply a real repository candidate before requesting comparison metadata."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    response = await client.post(
        f"/task-qa/sessions/{row['session_id']}/proposals/{proposal_id}/approve",
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    await session.commit()
    return benchmark, UUID(row["session_id"]), proposal_id, principal


@pytest.mark.parametrize("phase", ["discovery", "overlay"])
@pytest.mark.parametrize("change", [None, "picks", "scope", "import"])
async def test_experiment_remote_reads_release_locks_and_revalidate(
    isolated_engine,
    bundle_storage,
    api_app,
    approved_prompt,
    monkeypatch,
    change,
    phase,
):
    """Comparison GitHub reads allow committed edits and reject stale preparation."""
    benchmark, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    started, release = asyncio.Event(), asyncio.Event()
    github = api_app.state.github_app
    transport = github._client._transport
    original, transactions = transport.handler, []
    overlay_started = False
    overlay_completed = False
    original_build = workspace.build_overlays
    original_lock = workspace.lock_source

    async def build(*args, **kwargs):
        """Identify the existing overlay stream independently from detached bases."""
        nonlocal overlay_started, overlay_completed
        overlay_started = True
        result = await original_build(*args, **kwargs)
        overlay_completed = True
        return result

    monkeypatch.setattr(workspace, "build_overlays", build)
    async with factory() as db:

        async def source_lock(session, benchmark_id):
            """Final admission must not retain the overlay's workspace cache lock."""
            if session is db and overlay_completed:
                async with factory() as observer:
                    await observer.scalar(
                        sa.select(PromptWorkspace)
                        .where(PromptWorkspace.benchmark_id == benchmark_id)
                        .with_for_update(nowait=True)
                    )
            await original_lock(session, benchmark_id)

        monkeypatch.setattr(workspace, "lock_source", source_lock)

        async def paused(request):
            """Inspect real requests and pause before the concurrent mutation."""
            transactions.append((request.url.path, db.in_transaction()))
            async with factory() as observer:
                available = await observer.scalar(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"
                    ),
                    {"scope": f"prompt-source:{benchmark}"},
                )
                assert available, request.url.path
                await observer.get(
                    TaskQaSession, session_id, with_for_update={"nowait": True}
                )
            if not started.is_set() and (phase == "discovery" or overlay_started):
                started.set()
                await release.wait()
            return original(request)

        monkeypatch.setattr(transport, "handler", paused)
        pending = asyncio.create_task(
            routes.experiment(
                session_id,
                proposal_id,
                principal,
                db,
                api_app.state.services,
                github,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if change is not None:
                async with factory() as writer:
                    await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                    if change == "picks":
                        await workspace.clear_picks(writer, principal, benchmark)
                        # Explicit empty roots differ from the initial default source.
                        base = await workspace.load_base(writer, principal, benchmark)
                        current = await workspace.synchronize_workspace(
                            writer, bundle_storage, principal, base, create=True
                        )
                        assert current is not None
                        current.picked_skills, current.picked_files = [], []
                    elif change == "scope":
                        row = await writer.get_one(TaskQaSession, session_id)
                        await writer.refresh(row, with_for_update=True)
                        row.context = {**row.context, "editable_paths": []}
                    else:
                        link = await writer.get_one(RepoBenchmark, benchmark)
                        link.import_id = None
                    await writer.commit()
            release.set()
            if change is None:
                result = await asyncio.wait_for(pending, timeout=5)
                await db.commit()
                assert result["edited_overlay_id"]
                assert transactions and not any(
                    active for path, active in transactions if "/git/blobs/" not in path
                ), transactions
            else:
                with pytest.raises((HTTPException, workspace.WorkspaceRefused)):
                    await asyncio.wait_for(pending, timeout=5)
                await db.rollback()
                async with factory() as check:
                    proposal = await check.get_one(TaskQaProposal, proposal_id)
                    assert proposal.experiment == {}
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_experiment_accepts_authorized_canonical_rename(
    isolated_engine, bundle_storage, api_app, approved_prompt
):
    """Repeated prepared repository reads retain the first validated canonical bind."""
    benchmark, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        link = await db.get_one(RepoBenchmark, benchmark)
        source = await db.get_one(RepoSource, link.source_id)
        canonical = source.full_name
        source.full_name = "acme/previous-name"
        await db.commit()
        result = await routes.experiment(
            session_id,
            proposal_id,
            principal,
            db,
            api_app.state.services,
            api_app.state.github_app,
        )
        await db.commit()
        assert result["edited_overlay_id"]
        await db.refresh(source)
        assert source.full_name == canonical


async def test_cached_experiment_retry_does_not_fetch_github(
    isolated_engine, api_app, approved_prompt, monkeypatch
):
    """An accepted comparison retry returns its immutable metadata with GitHub down."""
    _, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        args = (
            session_id,
            proposal_id,
            principal,
            db,
            api_app.state.services,
            api_app.state.github_app,
        )
        result = await routes.experiment(*args)
        await db.commit()

        def unavailable(request):
            """Any network request would make the existing retry depend on GitHub."""
            pytest.fail(request.url.path)

        monkeypatch.setattr(
            api_app.state.github_app._client._transport, "handler", unavailable
        )
        assert await routes.experiment(*args) == result
