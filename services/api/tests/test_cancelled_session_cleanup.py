"""A cancelled session never leaves its backend holding locks.

Production evidence: `.notes/plans/probes/2026-10-28-asyncpg-cancel/result.md`."""

import asyncio

import sqlalchemy as sa
from asyncpg import connect_utils

from ge_api.db.session import dispose_engine, session_scope
from ge_api.db.tables import User
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Role

HOLDER = "cancel-holder"
WRITTEN = "cancel-written"


async def _refused_cancel(**_kwargs) -> None:
    """Fail as asyncpg's cancel does through the Cloud SQL proxy (direct TLS)."""
    raise ConnectionError("unexpected connection_lost() call")


async def _backend_alive(engine, pid: int) -> bool:
    """Whether a server backend with this pid still exists."""
    async with engine.connect() as conn:
        return bool(
            await conn.scalar(
                sa.text("select count(*) from pg_stat_activity where pid = :pid"),
                {"pid": pid},
            )
        )


async def test_cancelled_lock_wait_ends_its_backend(isolated_engine, monkeypatch):
    """A timeout during a lock wait ends the backend and frees what it wrote."""
    monkeypatch.setattr(connect_utils, "_cancel", _refused_cancel)
    url = isolated_engine.url.render_as_string(hide_password=False)
    settings = ApiSettings(database_url=url, cloud_sql_instance="")
    async with isolated_engine.begin() as seed:
        for user_id in (HOLDER, WRITTEN):
            await seed.execute(
                sa.insert(User).values(
                    user_id=user_id, role=Role.CONTRIBUTOR, display_name=user_id
                )
            )

    await dispose_engine()
    pids: list[int] = []
    try:
        async with isolated_engine.connect() as holder:
            await holder.execute(
                sa.select(User).where(User.user_id == HOLDER).with_for_update()
            )
            try:
                async with asyncio.timeout(1):
                    async with session_scope(settings) as session:
                        pids.append(
                            await session.scalar(sa.text("select pg_backend_pid()"))
                        )
                        await session.execute(
                            sa.update(User)
                            .where(User.user_id == WRITTEN)
                            .values(display_name="written")
                        )
                        await session.execute(
                            sa.select(User)
                            .where(User.user_id == HOLDER)
                            .with_for_update(read=True)
                        )
            except TimeoutError:
                pass
            alive = True
            for _ in range(50):
                alive = await _backend_alive(isolated_engine, pids[0])
                if not alive:
                    break
                await asyncio.sleep(0.1)
            assert not alive, "the cancelled session's backend outlived it"
            await holder.rollback()

        async with isolated_engine.begin() as writer:
            await writer.execute(sa.text("set local lock_timeout = '2s'"))
            await writer.execute(
                sa.update(User)
                .where(User.user_id == WRITTEN)
                .values(display_name="later")
            )
    finally:
        await dispose_engine()


async def test_more_cancelled_sessions_than_the_pool_holds_all_end(
    isolated_engine, monkeypatch
):
    """Twenty sessions cancelled in lock waits, past the pool's 15, all end."""
    monkeypatch.setattr(connect_utils, "_cancel", _refused_cancel)
    url = isolated_engine.url.render_as_string(hide_password=False)
    settings = ApiSettings(database_url=url, cloud_sql_instance="")
    writers = [f"cancel-writer-{n}" for n in range(20)]
    async with isolated_engine.begin() as seed:
        for user_id in (HOLDER, *writers):
            await seed.execute(
                sa.insert(User).values(
                    user_id=user_id, role=Role.CONTRIBUTOR, display_name=user_id
                )
            )

    await dispose_engine()
    pids: list[int] = []

    async def victim(user_id: str, deadline: float) -> None:
        """Write one row, then wait on the held row until the deadline cancels it."""
        try:
            async with asyncio.timeout(deadline):
                async with session_scope(settings) as session:
                    pids.append(
                        await session.scalar(sa.text("select pg_backend_pid()"))
                    )
                    await session.execute(
                        sa.update(User)
                        .where(User.user_id == user_id)
                        .values(display_name="written")
                    )
                    await session.execute(
                        sa.select(User)
                        .where(User.user_id == HOLDER)
                        .with_for_update(read=True)
                    )
        except TimeoutError:
            pass

    try:
        async with isolated_engine.connect() as holder:
            await holder.execute(
                sa.select(User).where(User.user_id == HOLDER).with_for_update()
            )
            await asyncio.gather(
                *(victim(user_id, 1 + n / 10) for n, user_id in enumerate(writers))
            )
            assert len(pids) > 15, "the sessions never outgrew the pool"
            alive = pids
            for _ in range(100):
                alive = [p for p in pids if await _backend_alive(isolated_engine, p)]
                if not alive:
                    break
                await asyncio.sleep(0.1)
            assert not alive, f"{len(alive)} cancelled backends outlived their sessions"
            await holder.rollback()

        async with isolated_engine.begin() as writer:
            await writer.execute(sa.text("set local lock_timeout = '2s'"))
            await writer.execute(
                sa.update(User)
                .where(User.user_id.in_(writers))
                .values(display_name="later")
            )
    finally:
        await dispose_engine()
