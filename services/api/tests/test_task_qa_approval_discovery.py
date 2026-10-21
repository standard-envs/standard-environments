"""Approval fetches remote inputs before its atomic, revalidated write phase."""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from prompt_workspace_helpers import forget_kept_blobs
from sqlalchemy.ext.asyncio import async_sessionmaker
from task_qa_prompt_concurrency_support import (
    saved_prompt_view as saved_prompt_view,
)
from task_qa_prompt_concurrency_support import (
    session as session,
)
from test_prompt_workspaces_api import ORCHESTRATOR, PLUGIN_FILES, _view
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables import (
    DraftRevision,
    PromptWorkspace,
    PromptWorkspaceFile,
    RepoBenchmark,
    RepoImport,
    RepoImportTask,
    RepoSource,
)
from ge_api.db.tables.task_qa import TaskQaEvent, TaskQaProposal, TaskQaSession
from ge_api.deps import get_session
from ge_api.prompt_workspace_schemas import PromptViewWrite
from ge_api.routers import task_qa_sessions as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import repo_imports
from ge_api.services import task_qa_approval as approval
from ge_api.services import task_qa_prompt_discovery as discovery_service
from ge_api.services import task_qa_proposals as proposals
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    create_or_resume_draft,
    read_draft_file,
)
from ge_api.testing import as_user
from ge_core.ports.storage import StoredObject
from ge_core.storage_stream import stored_chunks


@pytest.fixture
async def approval_candidate(client, session, saved_prompt_view, request):
    """Persist a real selected-prompt candidate with the production proposal shape."""
    benchmark, row, task_id, principal = saved_prompt_view
    path = getattr(request, "param", ORCHESTRATOR)
    if path != ORCHESTRATOR:
        saved = await _view(
            client, str(benchmark), {"open_paths": [path]}, principal.user_id
        )
        assert saved.status_code == 200, saved.text
    turn, route, headers, value = await read_selected(client, session, row, path)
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
                        "path": path,
                        "base_digest": value["digest"],
                        "content": "# Inspect the current diff carefully.\n",
                    }
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    await session.commit()
    return benchmark, row, task_id, principal, UUID(response.json()["proposal_id"])


async def test_approval_refuses_github_blob_with_mismatched_git_sha(
    isolated_engine, bundle_storage, api_app, approval_candidate, monkeypatch
):
    """Reject fetched bytes that do not match their advertised Git object id."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    session_id = UUID(row["session_id"])
    content = PLUGIN_FILES[ORCHESTRATOR]
    expected_sha = hashlib.sha1(
        b"blob %d\0" % len(content) + content, usedforsecurity=False
    ).hexdigest()
    wrong = b"# altered GitHub blob bytes\n"
    wrong_sha = hashlib.sha1(
        b"blob %d\0" % len(wrong) + wrong, usedforsecurity=False
    ).hexdigest()
    assert wrong_sha != expected_sha
    transport = api_app.state.github_app._client._transport
    original, observed = transport.handler, []

    def wrong_blob(request):
        """Return mismatched bytes only for the selected skill's Git blob request."""
        if request.url.path.endswith(f"/git/blobs/{expected_sha}"):
            observed.append(request.url.path)
            return httpx.Response(200, content=wrong)
        return original(request)

    monkeypatch.setattr(transport, "handler", wrong_blob)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)

    async def snapshot():
        """Read proposal, workspace and event state on an independent connection."""
        async with factory() as db:
            proposal = await db.get_one(TaskQaProposal, proposal_id)
            root = await db.scalar(
                sa.select(PromptWorkspace).where(
                    PromptWorkspace.benchmark_id == benchmark
                )
            )
            root_state = (
                None
                if root is None
                else (
                    root.import_id,
                    root.committed_overlay_id,
                    root.committed_commit,
                    root.picked_skills,
                    root.picked_files,
                    root.pr_number,
                    root.pr_url,
                    root.pr_branch,
                    root.pr_base_commit,
                    root.pr_paths,
                    root.content_revision,
                )
            )
            files = await db.execute(
                sa.select(
                    PromptWorkspaceFile.path,
                    PromptWorkspaceFile.digest,
                    PromptWorkspaceFile.size_bytes,
                    PromptWorkspaceFile.base_blob_sha,
                )
                .join(PromptWorkspace)
                .where(PromptWorkspace.benchmark_id == benchmark)
                .order_by(PromptWorkspaceFile.path)
            )
            events = await db.execute(
                sa.select(TaskQaEvent.sequence, TaskQaEvent.kind, TaskQaEvent.payload)
                .where(TaskQaEvent.session_id == session_id)
                .order_by(TaskQaEvent.sequence)
            )
            return (
                (proposal.status, proposal.result, proposal.changes),
                root_state,
                tuple(files.all()),
                tuple(events.all()),
            )

    async with factory() as db:
        await forget_kept_blobs(db)
    before = await snapshot()
    stored = AsyncMock(wraps=bundle_storage.put_bytes)
    monkeypatch.setattr(bundle_storage, "put_bytes", stored)
    async with factory() as db:
        with pytest.raises(workspace.WorkspaceRefused) as error:
            await routes.approve(
                session_id,
                proposal_id,
                principal,
                db,
                bundle_storage,
                api_app.state.github_app,
            )
        assert str(error.value) == f"Prepared prompt base changed: {ORCHESTRATOR}"
        await db.rollback()

    assert len(observed) == 1
    assert observed[0].endswith(expected_sha)
    assert await snapshot() == before
    assert all(call.args[0] != wrong for call in stored.call_args_list)


@pytest.mark.parametrize("legacy", [False, True])
async def test_approval_github_transport_has_no_open_transaction(
    isolated_engine, bundle_storage, api_app, approval_candidate, monkeypatch, legacy
):
    """Every real GitHub request, including base blobs and save validation, is idle."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    transport = api_app.state.github_app._client._transport
    original, observed = transport.handler, []
    async with factory() as db:
        if legacy:
            linked = await db.get_one(RepoBenchmark, benchmark)
            imported = await db.get_one(RepoImport, linked.import_id)
            linked.manifest_path, imported.manifest_path = None, None
            await db.commit()

        def recording(request):
            """Observe the actual HTTP transport and owning request connection."""
            observed.append(request.url.path)
            assert not db.in_transaction(), request.url.path
            return original(request)

        monkeypatch.setattr(transport, "handler", recording)
        approved = await routes.approve(
            UUID(row["session_id"]),
            proposal_id,
            principal,
            db,
            bundle_storage,
            api_app.state.github_app,
        )
        assert approved["status"] == "approved"
        assert observed
        async with factory() as observer:
            proposal = await observer.get_one(TaskQaProposal, proposal_id)
            assert proposal.status == "proposed"
            assert proposal.result == {}
            assert not await observer.scalar(
                sa.select(PromptWorkspaceFile.digest)
                .join(PromptWorkspace)
                .where(
                    PromptWorkspace.benchmark_id == benchmark,
                    PromptWorkspaceFile.path == ORCHESTRATOR,
                )
            )
            if legacy:
                linked = await observer.get_one(RepoBenchmark, benchmark)
                imported = await observer.get_one(RepoImport, linked.import_id)
                assert imported.manifest_path is None
            assert not await observer.scalar(
                sa.select(TaskQaEvent.sequence).where(
                    TaskQaEvent.session_id == UUID(row["session_id"]),
                    TaskQaEvent.kind == "approved",
                )
            )
        await db.commit()
        requests = len(observed)
        repeated = await routes.approve(
            UUID(row["session_id"]),
            proposal_id,
            principal,
            db,
            bundle_storage,
            api_app.state.github_app,
        )
        assert repeated == approved
        assert len(observed) == requests
        assert (
            await db.scalar(
                sa.select(sa.func.count())
                .select_from(TaskQaEvent)
                .where(
                    TaskQaEvent.session_id == UUID(row["session_id"]),
                    TaskQaEvent.kind == "approved",
                )
            )
            == 1
        )


@pytest.mark.parametrize(
    "approval_candidate", ["evals/tasks/alpha/instruction.md"], indirect=True
)
async def test_concurrent_approvals_replay_after_both_detached_preflights(
    client, isolated_engine, api_app, approval_candidate, monkeypatch
):
    """Concurrent HTTP approvals return one applied draft and one approved event."""
    _, row, task_id, principal, proposal_id = approval_candidate
    session_id = UUID(row["session_id"])
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        draft = await create_or_resume_draft(
            db, api_app.state.services.storage, principal, task_id
        )
        draft_id = draft.draft_id
        before = await db.scalar(
            sa.select(sa.func.count())
            .select_from(DraftRevision)
            .where(DraftRevision.draft_id == draft_id)
        )
        await db.commit()
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    both_prepared, release = asyncio.Event(), asyncio.Event()
    prepared_sessions = []
    original_prepare = approval.prepare_approval_inputs

    async def prepared(db, *args, **kwargs):
        """Hold both real completed preflights before either final row lock."""
        inputs = await original_prepare(db, *args, **kwargs)
        assert not db.in_transaction()
        prepared_sessions.append(db)
        if len(prepared_sessions) == 2:
            both_prepared.set()
        await release.wait()
        return inputs

    monkeypatch.setattr(approval, "prepare_approval_inputs", prepared)
    path = f"/task-qa/sessions/{session_id}/proposals/{proposal_id}/approve"
    pending = [
        asyncio.create_task(client.post(path, headers=as_user(principal.user_id)))
        for _ in range(2)
    ]
    try:
        await asyncio.wait_for(both_prepared.wait(), timeout=5)
        assert prepared_sessions[0] is not prepared_sessions[1]
        async with factory() as db:
            proposal = await db.get_one(TaskQaProposal, proposal_id)
            assert proposal.status == "proposed"
            assert not await db.scalar(
                sa.select(TaskQaEvent.sequence).where(
                    TaskQaEvent.session_id == session_id,
                    TaskQaEvent.kind == "approved",
                )
            )
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*pending), timeout=10)
    finally:
        release.set()
        for request in pending:
            if not request.done():
                request.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    assert [response.status_code for response in responses] == [200, 200], [
        response.text for response in responses
    ]
    assert responses[0].json() == responses[1].json()
    assert responses[0].json()["status"] == "approved"
    async with factory() as db:
        proposal = await db.get_one(TaskQaProposal, proposal_id)
        assert proposal.status == "approved"
        assert (
            await db.scalar(
                sa.select(sa.func.count())
                .select_from(DraftRevision)
                .where(DraftRevision.draft_id == draft_id)
            )
            == before + 1
        )
        assert (
            await db.scalar(
                sa.select(sa.func.count())
                .select_from(TaskQaEvent)
                .where(
                    TaskQaEvent.session_id == session_id,
                    TaskQaEvent.kind == "approved",
                )
            )
            == 1
        )
        saved = await read_draft_file(
            db, api_app.state.services.storage, principal, draft_id, "instruction.md"
        )
        assert saved.content == proposal.changes[0]["content"]


@pytest.mark.parametrize(
    "race",
    [
        "locks",
        "picks",
        "roots",
        "source",
        "import",
        "session",
        "owner",
        "deleted",
        "rejected",
        "proposal",
        "edit",
    ],
)
async def test_approval_revalidates_state_changed_during_github_fetch(
    isolated_engine, bundle_storage, api_app, approval_candidate, monkeypatch, race
):
    """Remote IO holds no conversation/source locks and cannot admit stale writes."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    session_id = UUID(row["session_id"])
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    transport = api_app.state.github_app._client._transport
    original = transport.handler
    started, release = asyncio.Event(), asyncio.Event()

    async def paused(request):
        """Pause the live access check, the remote read every approval makes."""
        if "/collaborators/" in request.url.path and not started.is_set():
            started.set()
            await release.wait()
        return original(request)

    async with factory() as approval_db:

        async def approve():
            """Commit the candidate only when the production route accepts it."""
            result = await routes.approve(
                session_id,
                proposal_id,
                principal,
                approval_db,
                bundle_storage,
                api_app.state.github_app,
            )
            await approval_db.commit()
            return result

        monkeypatch.setattr(transport, "handler", paused)
        pending = asyncio.create_task(approve())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with factory() as db:
                await db.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                await db.get_one(TaskQaSession, session_id, with_for_update=True)
                await workspace.lock_source(db, benchmark)
                if race == "picks":
                    await workspace.save_view(
                        db, principal, benchmark, PromptViewWrite(open_paths=[])
                    )
                elif race == "roots":
                    base = await workspace.load_base(db, principal, benchmark)
                    current = await workspace.synchronize_workspace(
                        db, bundle_storage, principal, base, create=True
                    )
                    current.picked_skills, current.picked_files = [], []
                elif race == "source":
                    linked = await db.get_one(RepoBenchmark, benchmark)
                    source = await db.get_one(RepoSource, linked.source_id)
                    source.github_user_id += 1
                elif race == "import":
                    linked = await db.get_one(RepoBenchmark, benchmark)
                    linked.import_id = None
                elif race == "session":
                    chat = await db.get_one(TaskQaSession, session_id)
                    chat.context_revision += 1
                elif race == "deleted":
                    await db.execute(
                        sa.delete(TaskQaSession).where(
                            TaskQaSession.session_id == session_id
                        )
                    )
                elif race == "rejected":
                    proposal = await db.get_one(TaskQaProposal, proposal_id)
                    proposal.status = "rejected"
                elif race == "owner":
                    chat = await db.get_one(TaskQaSession, session_id)
                    chat.owner_id = "dev-contributor"
                elif race == "proposal":
                    proposal = await db.get_one(TaskQaProposal, proposal_id)
                    proposal.changes = [
                        {**change, "content": "# Replaced after review.\n"}
                        for change in proposal.changes
                    ]
                elif race == "edit":
                    await workspace.save_prompt_file(
                        db,
                        bundle_storage,
                        principal,
                        api_app.state.github_app,
                        benchmark,
                        ORCHESTRATOR,
                        b"# Concurrent manual edit.\n",
                    )
                await db.commit()
            release.set()
            if race == "deleted":
                with pytest.raises(HTTPException) as error:
                    await asyncio.wait_for(pending, timeout=5)
                assert error.value.status_code == 404
                await approval_db.rollback()
                async with factory() as db:
                    assert await db.get(TaskQaProposal, proposal_id) is None
                return
            if race == "locks":
                result = await asyncio.wait_for(pending, timeout=5)
                assert result["status"] == "approved"
            else:
                with pytest.raises((HTTPException, workspace.WorkspaceRefused)):
                    await asyncio.wait_for(pending, timeout=5)
                await approval_db.rollback()
                async with factory() as db:
                    proposal = await db.get_one(TaskQaProposal, proposal_id)
                    assert proposal.status == (
                        "rejected" if race == "rejected" else "proposed"
                    )
                    assert proposal.result == {}
                    assert not await db.scalar(
                        sa.select(TaskQaEvent.sequence).where(
                            TaskQaEvent.session_id == session_id,
                            TaskQaEvent.kind == "approved",
                        )
                    )
                    edited = await db.scalar(
                        sa.select(PromptWorkspaceFile.digest)
                        .join(PromptWorkspace)
                        .where(
                            PromptWorkspace.benchmark_id == benchmark,
                            PromptWorkspaceFile.path == ORCHESTRATOR,
                        )
                    )
                    assert bool(edited) == (race == "edit")
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize(
    "approval_candidate", ["evals/tasks/alpha/instruction.md"], indirect=True
)
async def test_approval_rechecks_instruction_draft_after_detached_fetch(
    isolated_engine, bundle_storage, api_app, approval_candidate, monkeypatch
):
    """A draft edited during remote preflight retains its newer revision and bytes."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    transport = api_app.state.github_app._client._transport
    original = transport.handler
    started, release = asyncio.Event(), asyncio.Event()
    path = "evals/tasks/alpha/instruction.md"

    async def paused(request):
        """Pause authorization before the local instruction discovery phase."""
        if not started.is_set():
            started.set()
            await release.wait()
        return original(request)

    async with factory() as approval_db:

        async def approve():
            """Apply only if the current instruction still matches the reviewed base."""
            return await routes.approve(
                UUID(row["session_id"]),
                proposal_id,
                principal,
                approval_db,
                bundle_storage,
                api_app.state.github_app,
            )

        monkeypatch.setattr(transport, "handler", paused)
        pending = asyncio.create_task(approve())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with factory() as db:
                await db.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                await workspace.save_prompt_file(
                    db,
                    bundle_storage,
                    principal,
                    api_app.state.github_app,
                    benchmark,
                    path,
                    b"# Preserve the concurrent instruction edit.\n",
                )
                await db.commit()
            release.set()
            with pytest.raises(
                HTTPException, match="Prompt changed since this proposal"
            ):
                await asyncio.wait_for(pending, timeout=5)
            await approval_db.rollback()
            async with factory() as db:
                proposal = await db.get_one(TaskQaProposal, proposal_id)
                assert proposal.status == "proposed"
                chunks = await workspace.read_prompt_file(
                    db,
                    bundle_storage,
                    principal,
                    api_app.state.github_app,
                    benchmark,
                    path,
                )
                assert b"".join([chunk async for chunk in chunks]) == (
                    b"# Preserve the concurrent instruction edit.\n"
                )
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("count,size", [(200, 2048), (3, MAX_FILE_BYTES)])
async def test_approval_retains_cas_references_for_verified_bases(
    isolated_engine, bundle_storage, approval_candidate, monkeypatch, count, size
):
    """Keep allowed multi-file bases in CAS and fetch repeated Git SHAs only once."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as db:
        await forget_kept_blobs(db)
        source_id = (await db.get_one(RepoBenchmark, benchmark)).source_id
    entries = []
    for index in range(count):
        data = bytes([index // 2]) * size
        sha = hashlib.sha1(
            b"blob %d\0" % size + data, usedforsecurity=False
        ).hexdigest()
        entries.append(SimpleNamespace(path=f"skills/{index}.md", sha=sha))
    prepared = SimpleNamespace(
        prepared=SimpleNamespace(
            source=SimpleNamespace(source_id=source_id), tree=None, manifest_path=None
        ),
        token="token",
        full_name="owner/repo",
        reports=[SimpleNamespace(tree=entries)],
    )
    discovery = proposals.PromptDiscovery(
        [{"path": entry.path, "kind": "skill"} for entry in entries]
    )
    monkeypatch.setattr(discovery_service, "prepare_prompt_sources", AsyncMock())
    monkeypatch.setattr(
        discovery_service, "fetch_prompt_sources", AsyncMock(return_value=prepared)
    )
    monkeypatch.setattr(
        discovery_service, "discover_prompt_files", AsyncMock(return_value=discovery)
    )
    fetched = []
    async with factory() as db:
        chat = await db.get_one(TaskQaSession, UUID(row["session_id"]))
        proposal = await db.get_one(TaskQaProposal, proposal_id)
        template = proposal.changes[0]
        proposal.changes = [
            {
                **template,
                "path": entry.path,
                "target": {**template["target"], "path": entry.path},
            }
            for entry in entries
        ]

        async def blob(token, full_name, sha):
            """Generate each remote base without retaining a second copy in the test."""
            assert not db.in_transaction()
            fetched.append(sha)
            index = next(i for i, entry in enumerate(entries) if entry.sha == sha)
            yield bytes([index // 2]) * size

        inputs = await approval.prepare_approval_inputs(
            db, bundle_storage, principal, SimpleNamespace(blob=blob), chat, proposal
        )
        assert not db.in_transaction()
    expected = {entry.sha for entry in entries}
    assert set(inputs.committed_blobs) == expected
    assert all(
        isinstance(value, StoredObject) for value in inputs.committed_blobs.values()
    )
    assert len(fetched) == len(expected)
    for index, entry in enumerate(entries):
        stored = inputs.committed_blobs[entry.sha]
        assert stored.size_bytes == size
        data = b"".join(
            [
                chunk
                async for chunk in stored_chunks(bundle_storage, stored.digest, size)
            ]
        )
        assert data == bytes([index // 2]) * size


async def test_approval_refuses_oversized_blob_before_cas_storage(
    isolated_engine, bundle_storage, api_app, approval_candidate, monkeypatch
):
    """Refuse a remote file over the existing 2 MiB cap before publishing its bytes."""
    _, row, _, principal, proposal_id = approval_candidate
    stored = AsyncMock(wraps=bundle_storage.put_bytes)
    monkeypatch.setattr(bundle_storage, "put_bytes", stored)

    async def blob(token, full_name, sha):
        """Send a valid-size prefix followed by the byte that exceeds the cap."""
        yield b"x" * MAX_FILE_BYTES
        yield b"x"

    monkeypatch.setattr(api_app.state.github_app, "blob", blob)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as db:
        await forget_kept_blobs(db)
        chat = await db.get_one(TaskQaSession, UUID(row["session_id"]))
        proposal = await db.get_one(TaskQaProposal, proposal_id)
        with pytest.raises(HTTPException) as error:
            await approval.prepare_approval_inputs(
                db, bundle_storage, principal, api_app.state.github_app, chat, proposal
            )
        assert error.value.status_code == 413
        assert error.value.detail == "Prompt exceeds 2 MiB"
        assert not db.in_transaction()
    stored.assert_not_called()


async def test_approval_rename_and_finishing_import_share_source_first_lock_order(
    isolated_engine, bundle_storage, api_app, approval_candidate, monkeypatch
):
    """A repository rename cannot deadlock approval against a finishing import."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        linked = await db.get_one(RepoBenchmark, benchmark)
        current = await db.get_one(RepoImport, linked.import_id)
        source = await db.get_one(RepoSource, linked.source_id)
        source.full_name = "acme/previous-name"
        imported = RepoImport(
            source_id=linked.source_id,
            commit_sha="b" * 40,
            manifest_path=current.manifest_path,
            gate_evidence=current.gate_evidence,
            state="running",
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
        import_id = imported.import_id
    source_held, release, admitting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    source_waiting = asyncio.Event()
    original_lock = repo_imports._lock_source
    original_prepare = approval.prepare_approval_inputs
    original_import_lock = workspace.lock_source_import
    moving = None

    async def hold_source(db, source_id):
        """Pause the real finisher after it holds the source row."""
        await original_lock(db, source_id)
        source_held.set()
        await release.wait()

    async def finish():
        """Finish the next import on its own committed connection."""
        async with factory() as db:
            await repo_imports.finish_import(db, import_id)
            await db.commit()

    async def prepared(*args, **kwargs):
        """Start the finisher only after detached rename discovery rolled back."""
        nonlocal moving
        inputs = await original_prepare(*args, **kwargs)
        moving = asyncio.create_task(finish())
        await asyncio.wait_for(source_held.wait(), timeout=5)
        return inputs

    async def admission(db, benchmark_id):
        """Observe the final locked phase, beyond detached discovery."""
        if moving is not None:
            admitting.set()
        await original_import_lock(db, benchmark_id)

    def source_query_started(connection, cursor, statement, parameters, context, many):
        """Release the finisher only once approval starts its blocking source query."""
        if admitting.is_set() and (
            statement.startswith("UPDATE repo_sources ")
            or (
                statement.startswith("SELECT repo_sources.source_id")
                and "FOR UPDATE" in statement
            )
        ):
            source_waiting.set()

    monkeypatch.setattr(repo_imports, "_lock_source", hold_source)
    monkeypatch.setattr(approval, "prepare_approval_inputs", prepared)
    monkeypatch.setattr(workspace, "lock_source_import", admission)
    async with factory() as db:

        async def approve():
            """Run the real approval transaction and commit only if accepted."""
            result = await routes.approve(
                UUID(row["session_id"]),
                proposal_id,
                principal,
                db,
                bundle_storage,
                api_app.state.github_app,
            )
            await db.commit()
            return result

        sa.event.listen(
            isolated_engine.sync_engine, "before_cursor_execute", source_query_started
        )
        pending = asyncio.create_task(approve())
        try:
            await asyncio.wait_for(source_waiting.wait(), timeout=5)
            release.set()
            assert moving is not None
            result, finished = await asyncio.wait_for(
                asyncio.gather(pending, moving, return_exceptions=True), timeout=8
            )
            assert finished is None, repr(finished)
            assert isinstance(result, workspace.WorkspaceRefused), repr(result)
            assert "source or import changed" in str(result)
            await db.rollback()
            async with factory() as observer:
                linked = await observer.get_one(RepoBenchmark, benchmark)
                proposal = await observer.get_one(TaskQaProposal, proposal_id)
                source = await observer.get_one(RepoSource, linked.source_id)
                assert linked.import_id == import_id
                assert proposal.status == "proposed"
                assert source.full_name == "acme/previous-name"
        finally:
            release.set()
            tasks = [task for task in (pending, moving) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            sa.event.remove(
                isolated_engine.sync_engine,
                "before_cursor_execute",
                source_query_started,
            )


def test_detached_prompt_reads_do_not_import_proposal_orchestration():
    """Detached reads must not close the proposals-to-approval dependency cycle."""
    import ast
    import inspect

    from ge_api.services import task_qa_prompt_reads

    tree = ast.parse(inspect.getsource(task_qa_prompt_reads))
    forbidden = {"task_qa_proposals", "task_qa_approval"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not forbidden.intersection((node.module or "").split("."))
            if node.module == "ge_api.services":
                assert not forbidden.intersection(alias.name for alias in node.names)
