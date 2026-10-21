"""Exercise prompt-pick liveness against committed concurrent benchmark changes."""

from uuid import UUID

import sqlalchemy as sa
from prompt_workspace_helpers import SKILLS, _linked, _picks
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_prompt_lock_order import session as session
from test_repo_imports_api import COMMIT
from test_repo_imports_api import repo as repo  # noqa: F401
from test_repo_sources_api import OWNER

from ge_api.db.tables import CustomBenchmark, PromptWorkspace
from ge_api.deps import get_session
from ge_api.services.custom_benchmarks import archive_custom_benchmark
from ge_core.ports.identity import Principal, Role


async def test_picks_refuse_archive_committed_during_remote_read(
    client, session, users, repo, isolated_engine, api_app, monkeypatch
):
    """A real request sees an archive committed during detached GitHub reads."""
    benchmark, _ = await _linked(client, repo)
    await session.commit()
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    transport = api_app.state.github_app._client._transport
    original = transport.handler
    archived = False

    async def observe(request):
        """Archive in a separate transaction at the real tree transport boundary."""
        nonlocal archived
        response = original(request)
        if request.url.path.endswith(f"/git/trees/{COMMIT}") and not archived:
            async with factory() as concurrent:
                await archive_custom_benchmark(
                    concurrent,
                    Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
                    UUID(benchmark),
                )
                await concurrent.commit()
            archived = True
        return response

    monkeypatch.setattr(transport, "handler", observe)
    response = await _picks(client, benchmark, {"skills": [SKILLS], "files": []})
    assert archived
    assert response.status_code == 409, response.text
    assert "archived" in response.json()["detail"]
    async with factory() as check:
        row = await check.get_one(CustomBenchmark, UUID(benchmark))
        assert row.archived_at is not None
        assert await check.scalar(sa.select(PromptWorkspace)) is None
