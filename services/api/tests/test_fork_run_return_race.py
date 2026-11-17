"""A run return and an image re-import commit in either order without a stale return."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_corpus_ingest import ADMIN, fake_resolver, write_dataset
from test_fork_run_returns import _fork

from ge_api.db.tables import Task, TaskRunReturn, User
from ge_api.deps import get_session
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.fork_run_returns import bound_images
from ge_api.services.ingest import ingest_dataset
from ge_api.testing import as_user
from ge_core.ports.identity import Role


@pytest.fixture
async def pair(
    isolated_engine, bundle_storage, tmp_path, monkeypatch
) -> SimpleNamespace:
    """A committed corpus task, a fork of it that a corpus dataset also names, neither
    linked to an image, and the dataset whose re-import links the fork to one."""
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    again = write_dataset(tmp_path / "again", ["beta"])
    async with factory() as seed:
        seed.add(User(user_id=ADMIN.user_id, role=Role.ADMIN, display_name="Admin"))
        await seed.flush()
        first = write_dataset(tmp_path / "ds", ["alpha"])
        await ingest_dataset(seed, bundle_storage, ADMIN, first, record_images=False)
        parent = await seed.scalar(sa.select(Task).where(Task.name == "alpha"))
        assert parent is not None
        fork = await _fork(seed, parent, digest=harbor_content_digest(again / "beta"))
        await seed.commit()
    return SimpleNamespace(
        factory=factory, parent_id=parent.task_id, fork_id=fork.task_id, again=again
    )


async def _pin_snapshot(session: AsyncSession) -> None:
    """Open a transaction that keeps reading the rows as they are now."""
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    await session.execute(sa.select(sa.func.count()).select_from(Task))


async def _settled(pair: SimpleNamespace) -> tuple[list[UUID], bool]:
    """The forks still returned, and whether the two tasks ended bound differently."""
    async with pair.factory() as reader:
        returned = list(await reader.scalars(sa.select(TaskRunReturn.fork_task_id)))
        differ = await bound_images(reader, pair.fork_id) != await bound_images(
            reader, pair.parent_id
        )
    return returned, differ


async def _post_return(
    api_app, client: httpx.AsyncClient, session: AsyncSession, fork_id: UUID
) -> httpx.Response:
    """POST the fork's return as an admin, the route reading and writing on *session*
    instead of a fresh one."""

    async def one_session() -> AsyncIterator[AsyncSession]:
        """Hand the route the caller's session."""
        yield session

    api_app.dependency_overrides[get_session] = one_session
    return await client.post(
        f"/forks/{fork_id}/return-runs", headers=as_user(ADMIN.user_id)
    )


async def test_a_return_inserted_after_an_import_rebound_the_fork_removes_itself(
    pair, api_app, client, bundle_storage
) -> None:
    """The return read equal images, the import then linked one and committed, and the
    return inserted on that stale read: committing second, it drops itself and answers
    422 as the check does."""
    async with pair.factory() as returning, pair.factory() as importing:
        await _pin_snapshot(returning)
        await ingest_dataset(importing, bundle_storage, ADMIN, pair.again)
        await importing.commit()
        refused = await _post_return(api_app, client, returning, pair.fork_id)

    assert refused.status_code == 422, refused.text
    assert "binds its images differently" in refused.json()["detail"]
    assert await _settled(pair) == ([], True)


async def test_an_import_committing_after_a_return_removes_the_return_it_made_stale(
    pair, api_app, client, bundle_storage
) -> None:
    """The import read no return, the return then committed on the old images, and the
    import linked one after it: committing second, the import drops the return."""
    async with pair.factory() as importing, pair.factory() as returning:
        await _pin_snapshot(importing)
        made = await _post_return(api_app, client, returning, pair.fork_id)
        assert made.status_code == 200, made.text
        assert (await _settled(pair))[0] == [pair.fork_id]
        await ingest_dataset(importing, bundle_storage, ADMIN, pair.again)
        await importing.commit()

    assert await _settled(pair) == ([], True)
