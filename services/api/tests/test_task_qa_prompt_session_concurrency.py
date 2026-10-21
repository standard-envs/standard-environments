"""Session admission and saved prompt views remain consistent across transactions."""

import asyncio
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from task_qa_prompt_concurrency_support import (  # noqa: F401 -- pytest fixtures
    saved_prompt_view as saved_prompt_view,
)
from task_qa_prompt_concurrency_support import (
    session as session,
)
from test_prompt_workspaces_api import ORCHESTRATOR, REFERENCE, _put
from test_repo_imports_api import repo as repo  # noqa: F401 -- fixture
from test_task_qa_api import qa as qa  # noqa: F401 -- fixture
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables import RepoBenchmark
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.prompt_workspace_schemas import PromptPicks, PromptViewWrite
from ge_api.routers import task_qa_sessions as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import task_qa_proposals
from ge_api.task_qa_schemas import QaContext, QaContextUpdate, QaCreate, QaMessage


@pytest.mark.parametrize("operation", ["create", "read", "update", "send"])
async def test_qa_github_transport_has_no_open_request_transaction(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch, operation
):
    """Every actual GitHub request in QA admission runs after the DB phase commits."""
    benchmark, row, _, principal = saved_prompt_view
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    transport = api_app.state.github_app._client._transport
    original, observed = transport.handler, []
    async with factory() as db:

        def recording(request):
            """Observe the production HTTP transport and the real request session."""
            observed.append(request.url.path)
            assert not db.in_transaction(), request.url.path
            return original(request)

        monkeypatch.setattr(transport, "handler", recording)
        args = (principal, db, api_app.state.github_app, bundle_storage)
        if operation == "create":
            result = await routes.start_session(QaCreate(benchmark_id=benchmark), *args)
        elif operation == "read":
            result = await routes.read_session(UUID(row["session_id"]), *args)
        elif operation == "update":
            result = await routes.update_context(
                UUID(row["session_id"]),
                QaContextUpdate(
                    expected_revision=row["context_revision"], context=QaContext()
                ),
                *args,
            )
        else:
            result = await routes.send_message(
                UUID(row["session_id"]),
                QaMessage(
                    request_id=uuid4(),
                    message="Read current prompts",
                    context_revision=row["context_revision"],
                ),
                *args,
            )
        await db.commit()
        assert isinstance(result, dict)
        assert observed


async def test_send_reads_prompts_save_committed_after_discovery(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch
):
    """A committed view change before admission replaces the discovered selection."""
    benchmark, row, _, principal = saved_prompt_view
    discovered, release = asyncio.Event(), asyncio.Event()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    original_commit = AsyncSession.commit
    original_discover = task_qa_proposals.prompt_context_files
    completed_discovery = False
    async with factory() as send_db:

        async def completed(db, *args, **kwargs):
            """Identify the discovery commit independently of the remote preflight."""
            nonlocal completed_discovery
            result = await original_discover(db, *args, **kwargs)
            if db is send_db:
                completed_discovery = True
            return result

        async def delayed_commit(db):
            """Pause after discovery releases workspace locks and before admission."""
            await original_commit(db)
            if db is send_db and completed_discovery and not discovered.is_set():
                discovered.set()
                await release.wait()

        async def send():
            """Queue the production message, then inspect its retained context."""
            result = await routes.send_message(
                UUID(row["session_id"]),
                QaMessage(
                    request_id=uuid4(),
                    message="Use current prompts",
                    context_revision=row["context_revision"],
                ),
                principal,
                send_db,
                api_app.state.github_app,
                bundle_storage,
            )
            await send_db.commit()
            return result

        monkeypatch.setattr(AsyncSession, "commit", delayed_commit)
        monkeypatch.setattr(task_qa_proposals, "prompt_context_files", completed)
        pending = asyncio.create_task(send())
        try:
            await asyncio.wait_for(discovered.wait(), timeout=5)
            async with factory() as db:
                await workspace.save_view(
                    db, principal, benchmark, PromptViewWrite(open_paths=[REFERENCE])
                )
                await db.commit()
            release.set()
            result = await asyncio.wait_for(pending, timeout=5)
            async with factory() as db:
                turn = await db.get_one(TaskQaTurn, UUID(str(result["turn_id"])))
                assert turn.context["editable_paths"] == [REFERENCE]
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("operation", ["create", "update", "send"])
@pytest.mark.parametrize("change", ["set", "clear"])
async def test_picked_prompts_change_after_discovery_requires_reload(
    isolated_engine,
    bundle_storage,
    api_app,
    saved_prompt_view,
    monkeypatch,
    operation,
    change,
):
    """Committed pick changes cannot reuse a discovery with the same import ID."""
    benchmark, row, _, principal = saved_prompt_view
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    if change == "clear":
        async with factory() as db:
            source = await workspace.prepare_repo_read(db, principal, benchmark)
            await db.commit()
            prepared = await workspace.fetch_repo_read(source, api_app.state.github_app)
            await workspace.set_picks(
                db,
                bundle_storage,
                principal,
                benchmark,
                api_app.state.github_app,
                PromptPicks(skills=[ORCHESTRATOR.rsplit("/", 1)[0]], files=[]),
                prepared=prepared,
            )
            await db.commit()
    ready, release = asyncio.Event(), asyncio.Event()
    original_commit, original_discover = (
        AsyncSession.commit,
        task_qa_proposals.prompt_context_files,
    )
    completed_discovery = False
    async with factory() as request_db:

        async def discovered(db, *args, **kwargs):
            """Mark the real source listing before its transaction releases locks."""
            nonlocal completed_discovery
            result = await original_discover(db, *args, **kwargs)
            if db is request_db:
                completed_discovery = True
            return result

        async def delayed_commit(db):
            """Pause only after the actual discovery transaction has committed."""
            await original_commit(db)
            if db is request_db and completed_discovery and not ready.is_set():
                ready.set()
                await release.wait()

        async def mutate():
            """Run the production mutation against its real cached source listing."""
            args = (principal, request_db, api_app.state.github_app, bundle_storage)
            if operation == "create":
                return await routes.start_session(
                    QaCreate(benchmark_id=benchmark), *args
                )
            if operation == "update":
                return await routes.update_context(
                    UUID(row["session_id"]),
                    QaContextUpdate(
                        expected_revision=row["context_revision"],
                        context=QaContext(
                            editable_paths=row["context"]["editable_paths"],
                            prompt_selection=row["context"]["prompt_selection"],
                        ),
                    ),
                    *args,
                )
            return await routes.send_message(
                UUID(row["session_id"]),
                QaMessage(
                    request_id=uuid4(),
                    message="Use current picks",
                    context_revision=row["context_revision"],
                ),
                *args,
            )

        monkeypatch.setattr(AsyncSession, "commit", delayed_commit)
        monkeypatch.setattr(task_qa_proposals, "prompt_context_files", discovered)
        pending = asyncio.create_task(mutate())
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
            async with factory() as db:
                import_id = (await db.get_one(RepoBenchmark, benchmark)).import_id
                if change == "set":
                    source = await workspace.prepare_repo_read(db, principal, benchmark)
                    await db.commit()
                    prepared = await workspace.fetch_repo_read(
                        source, api_app.state.github_app
                    )
                    await workspace.set_picks(
                        db,
                        bundle_storage,
                        principal,
                        benchmark,
                        api_app.state.github_app,
                        PromptPicks(skills=[], files=[]),
                        prepared=prepared,
                    )
                else:
                    await workspace.clear_picks(db, principal, benchmark)
                await db.commit()
                assert (
                    await db.get_one(RepoBenchmark, benchmark)
                ).import_id == import_id
            release.set()
            with pytest.raises(HTTPException, match="picked prompts changed") as exc:
                await asyncio.wait_for(pending, timeout=5)
            assert exc.value.status_code == 409
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_prompt_revocation_waits_for_approval_permission_read_and_apply(
    client,
    session,
    isolated_engine,
    bundle_storage,
    api_app,
    saved_prompt_view,
    monkeypatch,
):
    """Revocation cannot commit between approval's permission read and apply."""
    benchmark, row, _, principal = saved_prompt_view
    turn, route, headers, value = await read_selected(
        client, session, row, ORCHESTRATOR
    )
    response = await client.post(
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
                        "content": "# Inspect the current diff carefully.\n",
                    }
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    await session.commit()
    proposal_id = UUID(response.json()["proposal_id"])
    selected, release, revoking = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_context, original_lock = (
        task_qa_proposals.prompt_context,
        workspace.lock_view,
    )
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as approval_db, factory() as revoke_db:

        async def paused_projection(db, *args, **kwargs):
            """Pause approval immediately after its real selection permission read."""
            context = await original_context(db, *args, **kwargs)
            if db is approval_db:
                selected.set()
                await release.wait()
            return context

        async def observed_lock(db, *args):
            """Observe the independent Prompts save attempting the shared view lock."""
            if db is revoke_db:
                revoking.set()
            await original_lock(db, *args)

        async def approve():
            """Apply and commit the real candidate using the production route."""
            result = await routes.approve(
                UUID(row["session_id"]),
                proposal_id,
                principal,
                approval_db,
                bundle_storage,
                api_app.state.github_app,
            )
            await approval_db.commit()
            return result

        async def revoke():
            """Remove the approved path through an independently committed view save."""
            await workspace.save_view(
                revoke_db, principal, benchmark, PromptViewWrite(open_paths=[])
            )
            await revoke_db.commit()

        monkeypatch.setattr(task_qa_proposals, "prompt_context", paused_projection)
        monkeypatch.setattr(workspace, "lock_view", observed_lock)
        pending, saving = asyncio.create_task(approve()), None
        try:
            await asyncio.wait_for(selected.wait(), timeout=5)
            saving = asyncio.create_task(revoke())
            await asyncio.wait_for(revoking.wait(), timeout=5)
            finished, _ = await asyncio.wait([saving], timeout=0.25)
            assert not finished, (
                "Revocation committed before approval applied its candidate"
            )
            release.set()
            approved, _ = await asyncio.wait_for(
                asyncio.gather(pending, saving), timeout=8
            )
            assert approved["status"] == "approved"
            assert (
                await workspace.read_view(revoke_db, principal, benchmark)
            ).open_paths == []
        finally:
            release.set()
            tasks = [task for task in (pending, saving) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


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
        discovery = await task_qa_proposals.discover_prompt_files(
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
                mode="update",
                discovery=discovery,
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


async def _completed_projection_proposal(client, session, row):
    """Create the real approval candidate and finish its turn before racing locks."""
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
    return proposal_id


async def _project_prompt_context(
    operation, session_id, row, principal, db, github, bundle_storage
):
    """Run one reader route and commit the request independently of its writer."""
    if operation == "restore":
        result = await routes.read_session(
            session_id,
            principal,
            db,
            github,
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
            db,
            github,
            bundle_storage,
        )
    await db.commit()
    return result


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
        proposal_id = await _completed_projection_proposal(client, session, row)

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    projected, release_projection, writer_waiting = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    projection_method = (
        "prompt_context" if operation == "restore" else "prompt_context_files"
    )
    original_context = getattr(task_qa_proposals, projection_method)
    async with factory() as projection_db, factory() as writer_db:
        writer_finished = asyncio.Event()
        original_commit = projection_db.commit

        async def released_commit():
            """Let the writer finish once discovery has released workspace locks."""
            await original_commit()
            if projected.is_set():
                await writer_finished.wait()

        monkeypatch.setattr(projection_db, "commit", released_commit)

        async def delayed_projection(db, *args, **kwargs):
            """Pause after source work has acquired its real workspace lock."""
            context = await original_context(db, *args, **kwargs)
            if db is projection_db:
                projected.set()
                await release_projection.wait()
            return context

        async def project():
            """Project through the selected production route in its own request."""
            return await _project_prompt_context(
                operation,
                session_id,
                row,
                principal,
                projection_db,
                api_app.state.github_app,
                bundle_storage,
            )

        async def write():
            """Race a real context update or approval against source projection."""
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
            writer_finished.set()

        monkeypatch.setattr(task_qa_proposals, projection_method, delayed_projection)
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
