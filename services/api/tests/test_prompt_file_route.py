"""Prompt file routes roll back canceled writes and commit before streaming."""

import asyncio

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _files, _linked, _put
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_lock_order import session as session
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api.db.tables import DraftRevision, TaskDraft
from ge_api.deps import get_session
from ge_api.services import prompt_instruction_recovery
from ge_api.services import prompt_workspaces as workspace
from ge_api.testing import as_user


@pytest.fixture
async def file_request(
    client, session, users, repo, isolated_engine, api_app, monkeypatch
):
    """Exercise actual prompt-file requests over an edited imported instruction."""
    benchmark, _ = await _linked(client, repo)
    path = "evals/tasks/alpha/instruction.md"
    assert (await _put(client, benchmark, path, b"Retained edit.\n")).status_code == 200

    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)

    async def request(operation):
        """Use the unchanged public route and authentication for each file action."""
        if operation == "read":
            return await client.get(_files(benchmark, path), headers=as_user(OWNER))
        if operation == "save":
            return await _put(client, benchmark, path, b"Updated edit.\n")
        return await client.delete(_files(benchmark, path), headers=as_user(OWNER))

    return request


@pytest.mark.parametrize("operation", ["save", "discard"])
async def test_cancelled_file_write_rolls_back_completed_child_mutation(
    file_request,
    session,
    isolated_engine,
    monkeypatch,
    operation,
):
    """A drained child write cannot commit after the public request was canceled."""
    before = {
        draft.draft_id: draft.current_revision_id
        for draft in await session.scalars(sa.select(TaskDraft))
    }
    revisions = set(await session.scalars(sa.select(DraftRevision.revision_id)))
    await session.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    original = prompt_instruction_recovery.write_draft_file

    async def blocked(*args, **kwargs):
        """Perform a real revision write before holding the canceled operation."""
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(prompt_instruction_recovery, "write_draft_file", blocked)
    request = asyncio.create_task(file_request(operation))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
        async with factory() as check:
            assert {
                draft.draft_id: draft.current_revision_id
                for draft in await check.scalars(sa.select(TaskDraft))
            } == before
            assert (
                set(await check.scalars(sa.select(DraftRevision.revision_id)))
                == revisions
            )
    finally:
        release.set()
        if not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("ending", ["complete", "close"])
async def test_file_route_commits_and_releases_preparation_before_streaming(
    client, session, users, repo, bundle_storage, api_app, monkeypatch, edited, ending
):
    """The route commits before the CAS stream begins; a first committed read copies
    the GitHub blob into CAS and closes that response during preparation."""
    from uuid import UUID

    from prompt_workspace_helpers import ORCHESTRATOR, PLUGIN_FILES

    from ge_api.routers import prompt_workspaces as routes
    from ge_core.ports.identity import Principal, Role

    benchmark, _ = await _linked(client, repo)
    expected = PLUGIN_FILES[ORCHESTRATOR]
    if edited:
        expected = b"Saved skill bytes.\n"
        saved = await _put(client, benchmark, ORCHESTRATOR, expected)
        assert saved.status_code == 200, saved.text
    github = api_app.state.github_app
    readers, responses = [], []
    original = bundle_storage.open_reader
    sha = workspace._blob_sha(PLUGIN_FILES[ORCHESTRATOR])

    def opened(*args, **kwargs):
        """Retain real CAS readers so early close can be checked without a stub."""
        reader = original(*args, **kwargs)
        readers.append(reader)
        return reader

    async def received(response):
        """Observe the real GitHub response without consuming its stream early."""
        if response.request.url.path.endswith("/git/blobs/" + sha):
            responses.append(response)

    monkeypatch.setattr(bundle_storage, "open_reader", opened)
    github._client.event_hooks["response"].append(received)
    response = await routes.read_file(
        UUID(benchmark),
        ORCHESTRATOR,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        session,
        bundle_storage,
        github,
        None,
    )
    assert response.status_code == 200
    assert not session.in_transaction()
    assert readers == []
    assert [r.is_closed for r in responses] == ([] if edited else [True])
    chunks = response.body_iterator
    try:
        if ending == "complete":
            data = b"".join([chunk async for chunk in chunks])
        else:
            data = await anext(chunks)
        assert data == expected
    finally:
        await chunks.aclose()
    assert len(readers) == 1 and readers[0].closed
    assert len(responses) == (0 if edited else 1)
