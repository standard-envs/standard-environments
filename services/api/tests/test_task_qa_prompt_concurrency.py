"""Committed independent transactions preserve shared Prompts and QA selections."""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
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

from ge_api.db.tables import RepoBenchmark, RepoImport, RepoImportTask
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.prompt_workspace_schemas import PromptPicks, PromptViewWrite
from ge_api.routers import task_qa as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import repo_imports, task_qa_proposals
from ge_api.task_qa_schemas import QaContext, QaContextUpdate, QaCreate, QaMessage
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
                )
            else:
                result = await routes.update_context(
                    UUID(row["session_id"]),
                    QaContextUpdate(
                        expected_revision=row["context_revision"],
                        context=QaContext(
                            editable_paths=row["context"]["editable_paths"],
                            prompt_selection=row["context"]["prompt_selection"],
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
                    QaCreate(benchmark_id=benchmark), *args
                )
            if operation == "update":
                return await routes.update_context(
                    UUID(row["session_id"]),
                    QaContextUpdate(
                        expected_revision=row["context_revision"],
                        context=QaContext(
                            prompt_selection=row["context"]["prompt_selection"],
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


async def test_prompts_save_finishes_while_qa_lists_repository_files(
    isolated_engine, bundle_storage, api_app, saved_prompt_view, monkeypatch
):
    """Slow prompt IO cannot block a Prompts save, whose bulk tasks QA must retain."""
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
                mode="update",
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
                    QaCreate(benchmark_id=benchmark), *args
                )
            elif operation == "update":
                result = await routes.update_context(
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
