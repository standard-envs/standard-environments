"""Prompt reads keep the import's tree and committed blobs, and are never refused."""

import asyncio

import sqlalchemy as sa
from prompt_workspace_helpers import (
    ORCHESTRATOR,
    PLUGIN_FILES,
    PROMPTS_MANIFEST,
    _files,
    _linked,
    _listing,
    _put,
    committed,
    forget_kept_blobs,
)
from prompt_workspace_helpers import (
    repo as repo,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_lock_order import session as session
from test_repo_imports_api import REPO
from test_repo_sources_api import OWNER, PERMISSION, recorded

from ge_api.db.tables import RepoBlobObject, RepoImportTree
from ge_api.deps import get_session
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import repo_blobs
from ge_api.testing import as_user

SECURITY = "src/plugin/skills/review-security/SKILL.md"


async def _read(client, benchmark_id: str, path: str = ORCHESTRATOR):
    """GET one prompt file as its owner."""
    return await client.get(_files(benchmark_id, path), headers=as_user(OWNER))


async def test_second_read_makes_no_github_tree_or_blob_calls(
    client, session, users, repo
) -> None:
    """The first read keeps the commit tree and the blob; later reads use the copies."""
    benchmark, _ = await _linked(client, repo)
    first = await _read(client, benchmark)
    assert first.status_code == 200, first.text
    assert first.content == PLUGIN_FILES[ORCHESTRATOR]
    kept = await session.scalar(sa.select(RepoImportTree.tree))
    assert kept and set(kept[0]) == {"path", "mode", "kind", "sha", "size"}
    sha = workspace._blob_sha(PLUGIN_FILES[ORCHESTRATOR])
    assert await session.scalar(
        sa.select(RepoBlobObject.digest).where(RepoBlobObject.blob_sha == sha)
    )

    repo.blob_reads = repo.tree_reads = 0
    again = await _read(client, benchmark)
    listing = await _listing(client, benchmark)

    assert again.status_code == 200 and again.content == PLUGIN_FILES[ORCHESTRATOR]
    assert listing.status_code == 200, listing.text
    assert repo.blob_reads == 0
    assert repo.tree_reads == 0


async def test_ten_concurrent_reads_by_one_user_all_succeed(
    client, session, users, repo, isolated_engine, api_app, monkeypatch
) -> None:
    """No per-user or per-process slot refuses parallel prompt reads."""
    benchmark, _ = await _linked(client, repo)
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)

    responses = await asyncio.gather(*(_read(client, benchmark) for _ in range(10)))

    assert [response.status_code for response in responses] == [200] * 10
    assert {response.content for response in responses} == {PLUGIN_FILES[ORCHESTRATOR]}


async def test_blob_with_other_bytes_is_refused_and_not_kept(
    client, session, users, repo
) -> None:
    """GitHub bytes that do not hash to the tree's sha never enter the cache."""
    benchmark, _ = await _linked(client, repo)
    sha = workspace._blob_sha(PLUGIN_FILES[ORCHESTRATOR])
    repo.install(
        committed(repo, manifest=PROMPTS_MANIFEST)
        | {f"GET {REPO}/git/blobs/{sha}": (200, b"tampered bytes\n")}
    )

    refused = await _read(client, benchmark)

    assert refused.status_code == 409, refused.text
    # Imports keep their task folders' blobs too, so only this blob's rows count.
    kept = sa.select(sa.func.count()).where(RepoBlobObject.blob_sha == sha)
    assert await session.scalar(kept) == 0


async def test_revoked_access_refuses_a_kept_blob(client, session, users, repo) -> None:
    """A cached file still passes the live GitHub access check before it is served."""
    benchmark, _ = await _linked(client, repo)
    assert (await _read(client, benchmark)).status_code == 200
    repo.install(
        committed(repo, manifest=PROMPTS_MANIFEST)
        | {PERMISSION: (200, recorded("collaborator_permission_none"))}
    )

    refused = await _read(client, benchmark)

    assert refused.status_code == 409, refused.text
    assert "no longer has access" in refused.json()["detail"]


async def test_a_read_paused_on_github_does_not_hold_up_another_read(
    client, session, users, repo, isolated_engine, api_app, monkeypatch
) -> None:
    """Readers share the source locks, so one slow GitHub read queues no other."""
    benchmark, _ = await _linked(client, repo)
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    original, paused, release = workspace.read_repo, asyncio.Event(), asyncio.Event()

    async def first_waits(*args, **kwargs):
        """Hold the first read inside its GitHub read until released."""
        if not paused.is_set():
            paused.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(workspace, "read_repo", first_waits)
    first = asyncio.create_task(_read(client, benchmark))
    try:
        await asyncio.wait_for(paused.wait(), timeout=5)
        second = await asyncio.wait_for(_read(client, benchmark), timeout=5)
    finally:
        release.set()
    assert second.status_code == 200, second.text
    assert (await first).status_code == 200


async def test_a_blob_github_no_longer_has_is_refused_not_an_error(
    client, session, users, repo
) -> None:
    """A tree entry whose blob GitHub answers 404 for is a 409, and nothing is kept."""
    benchmark, _ = await _linked(client, repo)
    sha = workspace._blob_sha(PLUGIN_FILES[ORCHESTRATOR])
    repo.install(
        committed(repo, manifest=PROMPTS_MANIFEST)
        | {f"GET {REPO}/git/blobs/{sha}": (404, {"message": "Not Found"})}
    )

    refused = await _read(client, benchmark)

    assert refused.status_code == 409, refused.text
    # Imports keep their task folders' blobs too, so only this blob's rows count.
    kept = sa.select(sa.func.count()).where(RepoBlobObject.blob_sha == sha)
    assert await session.scalar(kept) == 0


async def test_a_blob_larger_than_the_prompt_cap_is_refused_and_not_kept(
    client, session, users, repo
) -> None:
    """GitHub bytes past 2 MiB for a small tree entry are a 413, never served unread."""
    from ge_api.services.authoring import MAX_FILE_BYTES

    benchmark, _ = await _linked(client, repo)
    sha = workspace._blob_sha(PLUGIN_FILES[ORCHESTRATOR])
    repo.install(
        committed(repo, manifest=PROMPTS_MANIFEST)
        | {f"GET {REPO}/git/blobs/{sha}": (200, b"x" * (MAX_FILE_BYTES + 1))}
    )

    refused = await _read(client, benchmark)

    assert refused.status_code == 413, refused.status_code
    # Imports keep their task folders' blobs too, so only this blob's rows count.
    kept = sa.select(sa.func.count()).where(RepoBlobObject.blob_sha == sha)
    assert await session.scalar(kept) == 0


async def test_loading_a_base_leaves_the_kept_tree_unread(
    client, session, users, repo, isolated_engine
) -> None:
    """Saves, view writes and instruction reads load a base without the whole tree."""
    from uuid import UUID

    from ge_core.ports.identity import Principal, Role

    benchmark, _ = await _linked(client, repo)
    assert (await _read(client, benchmark)).status_code == 200
    assert await session.scalar(sa.select(sa.func.count()).select_from(RepoImportTree))
    tables: list[str] = []

    def record(connection, cursor, statement, parameters, context, many):
        """Note each statement that names the kept-tree table."""
        if "repo_import_trees" in statement:
            tables.append(statement)

    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", record)
    try:
        await workspace.load_base(session, owner, UUID(benchmark))
    finally:
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", record)

    assert tables == []


async def test_a_cold_blob_fetch_does_not_hold_the_workspace_row(
    client, session, users, repo, isolated_engine, api_app, monkeypatch
) -> None:
    """A first read copies its blob before locking the workspace row others need."""
    benchmark, _ = await _linked(client, repo)
    saved = await _put(client, benchmark, ORCHESTRATOR, b"# Edited.\n")
    assert saved.status_code == 200, saved.text
    await forget_kept_blobs(session)
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    original, paused = repo_blobs.fetch_verified_blob, asyncio.Event()
    release = asyncio.Event()

    async def first_waits(*args, **kwargs):
        """Hold the first cold fetch inside GitHub until released."""
        if not paused.is_set():
            paused.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(repo_blobs, "fetch_verified_blob", first_waits)
    first = asyncio.create_task(_read(client, benchmark, SECURITY))
    try:
        await asyncio.wait_for(paused.wait(), timeout=5)
        second = await asyncio.wait_for(_read(client, benchmark), timeout=5)
    finally:
        release.set()
    assert second.status_code == 200, second.text
    assert second.content == b"# Edited.\n"
    assert (await first).status_code == 200
