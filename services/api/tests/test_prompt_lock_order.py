"""Prompt operations retain admission and acquire source locks before dependent rows."""

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    OWNER,
    PLUGIN_FILES,
    STRANGER,
    _linked,
    _put,
    _share,
)
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import message, runtime
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import (
    CustomBenchmark,
    PromptWorkspace,
    RepoBenchmark,
    RepoImportTree,
    RepoSource,
)
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.prompt_workspace_schemas import PromptPicks
from ge_api.routers import prompt_workspaces as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import skill_refinement_drafts, task_qa_approval, task_qa_proposals
from ge_api.services.benchmark_sharing import require_grant_change
from ge_api.services.task_qa import digest
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.fixture
async def session(isolated_engine):
    """Persist fixture writes for independent request transactions."""
    async with AsyncSession(
        isolated_engine, expire_on_commit=False, autoflush=False
    ) as db:
        yield db


@pytest.fixture
async def repository_proposal(client, session, qa, repo):
    """Create a real runtime proposal against an existing repository workspace."""
    benchmark, source = await _linked(client, repo)
    from test_repo_imports_api import _imports

    imported = await _imports(client, source)
    assert (
        await _put(
            client, benchmark, ORCHESTRATOR, b"# Existing workspace edit.\n", ADMIN
        )
    ).status_code == 200
    assert (
        await _put(client, benchmark, ORCHESTRATOR, PLUGIN_FILES[ORCHESTRATOR], ADMIN)
    ).status_code == 200
    created = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark,
            "context": {
                "editable_paths": [ORCHESTRATOR],
                "task_ids": [task["task_id"] for task in imported[0]["tasks"]],
            },
        },
    )
    assert created.status_code == 201, created.text
    row = created.json()
    turn, _ = await message(client, row)
    route, headers = await runtime(session, row)
    assert (await client.post(route + "/next", headers=headers)).status_code == 200
    response = await client.post(
        route + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Require evidence",
                "changes": [
                    {
                        "path": ORCHESTRATOR,
                        "base_digest": digest(PLUGIN_FILES[ORCHESTRATOR]),
                        "content": "# Preserve checks and require evidence.\n",
                    }
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    await session.commit()
    return (
        UUID(benchmark),
        UUID(source),
        UUID(row["session_id"]),
        UUID(response.json()["proposal_id"]),
    )


async def test_qa_proposal_waits_for_source_before_locking_workspace(
    client,
    session,
    isolated_engine,
    api_app,
    repository_proposal,
    monkeypatch,
):
    """A concurrent source owner can still lock the workspace while QA waits."""
    benchmark, _, session_id, proposal_id = repository_proposal
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    async with factory() as preparing:
        row = await preparing.get_one(TaskQaSession, session_id)
        proposal = await preparing.get_one(TaskQaProposal, proposal_id)
        inputs = await task_qa_approval.prepare_approval_inputs(
            preparing,
            api_app.state.services.storage,
            principal,
            api_app.state.github_app,
            row,
            proposal,
        )
    requested = asyncio.Event()
    original = workspace.lock_source
    async with factory() as owner, factory() as caller, factory() as observer:
        await original(owner, benchmark)

        async def observed(db, target, *, shared=False):
            """Observe the exact source-lock request without replacing its lock."""
            if db is caller:
                requested.set()
            await original(db, target, shared=shared)

        monkeypatch.setattr(workspace, "lock_source", observed)

        async def invoke():
            """Run the actual proposal orchestration in its request transaction."""
            row = await caller.get_one(TaskQaSession, session_id)
            proposal = await caller.get_one(TaskQaProposal, proposal_id)
            await task_qa_proposals.approve_proposal(
                caller,
                api_app.state.services.storage,
                principal,
                api_app.state.github_app,
                row,
                proposal,
                inputs,
            )
            await caller.commit()

        pending = asyncio.create_task(invoke())
        try:
            await asyncio.wait_for(requested.wait(), timeout=5)
            assert (
                await observer.scalar(
                    sa.select(PromptWorkspace.workspace_id)
                    .where(PromptWorkspace.benchmark_id == benchmark)
                    .with_for_update(nowait=True)
                )
                is not None
            )
        finally:
            await observer.rollback()
            await owner.commit()
            await asyncio.wait_for(pending, timeout=10)


async def test_refinement_source_wait_does_not_hold_the_import_link(
    isolated_engine, api_app, repository_proposal
):
    """A source-row writer can finish its link update before refinement locks it."""
    benchmark, source_id, _, _ = repository_proposal
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    requested = asyncio.Event()
    async with factory() as owner, factory() as caller, factory() as observer:
        await owner.get_one(RepoSource, source_id, with_for_update=True)

        def source_query(
            connection, cursor, statement, parameters, context, executemany
        ):
            """Observe SQL submission before the source row lock can return."""
            if "repo_sources" in statement and "FOR UPDATE" in statement:
                requested.set()

        sa.event.listen(
            isolated_engine.sync_engine, "before_cursor_execute", source_query
        )

        async def invoke():
            """Take a real frozen refinement snapshot and commit its provenance."""
            snapshot = await skill_refinement_drafts.prompt_snapshot(
                caller,
                api_app.state.services.storage,
                Principal(user_id=ADMIN, role=Role.ADMIN),
                benchmark,
                api_app.state.github_app,
            )
            await caller.commit()
            return snapshot

        pending = asyncio.create_task(invoke())
        try:
            await asyncio.wait_for(requested.wait(), timeout=5)
            await observer.execute(
                sa.select(RepoBenchmark.benchmark_id)
                .where(RepoBenchmark.benchmark_id == benchmark)
                .with_for_update(nowait=True)
            )
        finally:
            await observer.rollback()
            await owner.commit()
            await asyncio.wait_for(pending, timeout=10)
            sa.event.remove(
                isolated_engine.sync_engine, "before_cursor_execute", source_query
            )


@pytest.mark.parametrize("operation", ["listing", "picks"])
async def test_concurrent_listings_both_complete(
    isolated_engine, api_app, repository_proposal, monkeypatch, operation
):
    """A second request completes while the first is paused after its remote read."""
    benchmark, _, _, _ = repository_proposal
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    fetched, release = asyncio.Event(), asyncio.Event()
    original = routes.fetch_repo_read
    calls = 0

    async def paused(*args, **kwargs):
        """Pause the first request after its real remote fetch."""
        nonlocal calls
        calls += 1
        first = calls == 1
        result = await original(*args, **kwargs)
        if first:
            fetched.set()
            await release.wait()
        return result

    monkeypatch.setattr(routes, "fetch_repo_read", paused)
    async with factory() as first_db, factory() as second_db:

        async def listing(db):
            """Run the real GET handler with independent request transactions."""
            if operation == "picks":
                return await routes.put_picks(
                    benchmark,
                    PromptPicks(skills=[], files=[]),
                    Principal(user_id=ADMIN, role=Role.ADMIN),
                    db,
                    api_app.state.services.storage,
                    api_app.state.github_app,
                )
            return await routes.read_prompts(
                benchmark,
                Principal(user_id=ADMIN, role=Role.ADMIN),
                db,
                api_app.state.services.storage,
                api_app.state.github_app,
            )

        pending = asyncio.create_task(listing(first_db))
        try:
            await asyncio.wait_for(fetched.wait(), timeout=5)
            second = await asyncio.wait_for(listing(second_db), timeout=10)
            assert calls == 2
        finally:
            release.set()
            result = await asyncio.wait_for(pending, timeout=10)
        for done in (result, second):
            if operation == "listing":
                assert done.skills and done.tasks
            else:
                assert done == PromptPicks(skills=[], files=[])


async def test_task_qa_keeps_the_import_tree_it_reads(
    session, isolated_engine, api_app, repository_proposal
):
    """Task QA discards its discovery writes but keeps the tree it fetched."""
    from ge_api.services.task_qa_prompt_reads import prepare_prompt_inputs

    _, _, session_id, proposal_id = repository_proposal
    await session.execute(sa.delete(RepoImportTree))
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as preparing:
        row = await preparing.get_one(TaskQaSession, session_id)
        proposal = await preparing.get_one(TaskQaProposal, proposal_id)
        turn = await preparing.get_one(TaskQaTurn, proposal.turn_id)
        await prepare_prompt_inputs(
            preparing,
            api_app.state.services.storage,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            api_app.state.github_app,
            row,
            turn.context,
            {change["path"] for change in proposal.changes},
        )

    kept = await session.scalar(sa.select(sa.func.count()).select_from(RepoImportTree))
    assert kept == 1


async def test_a_revocation_waits_for_a_shared_prompt_write(
    client, session, users, isolated_engine, repo
):
    """A revocation waits on the lock a prompt write holds through commit, so the grant
    cannot go between the write's final check and its commit."""
    benchmark, _ = await _linked(client, repo)
    await _share(session, benchmark, can_edit=True)
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    async with factory() as writing, factory() as revoking:
        await workspace._locked_base(writing, grantee, UUID(benchmark))
        await revoking.execute(sa.text("set local lock_timeout = '200ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await require_grant_change(revoking, owner, UUID(benchmark))


async def test_a_shared_prompt_write_does_not_wait_for_the_benchmark_row(
    client, session, users, isolated_engine, repo
):
    """Deletion locks the benchmark, then cascades to the link a write holds, and import
    takes the reverse order, so a write that waited for that row would deadlock one."""
    benchmark, _ = await _linked(client, repo)
    await _share(session, benchmark, can_edit=True)
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    async with factory() as deleting, factory() as writing:
        await deleting.execute(
            sa.select(CustomBenchmark.benchmark_id)
            .where(CustomBenchmark.benchmark_id == UUID(benchmark))
            .with_for_update()
        )
        await writing.execute(sa.text("set local lock_timeout = '200ms'"))
        await workspace._locked_base(writing, grantee, UUID(benchmark))
