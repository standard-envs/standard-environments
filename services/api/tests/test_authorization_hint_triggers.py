"""The `AUTH_TABLES` triggers announce a publish and a share edit, because a stream's
read right can end through either (migration 7b2e9c41a5d8 adds the two columns)."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import asyncpg
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import CustomBenchmark, User
from ge_api.services.task_qa_commands import COMMAND_CHANNEL
from ge_core.ports.identity import Role


@pytest.fixture
async def hints(isolated_engine):
    """Every payload committed on the command channel, in commit order."""
    received: asyncio.Queue[str] = asyncio.Queue()
    dsn = isolated_engine.url.set(drivername="postgresql").render_as_string(
        hide_password=False
    )
    connection = await asyncpg.connect(dsn)
    await connection.add_listener(
        COMMAND_CHANNEL,
        lambda _c, _pid, _channel, payload: received.put_nowait(payload),
    )
    try:
        yield received
    finally:
        await connection.close()


async def _until_sentinel(received: asyncio.Queue[str]) -> list[str]:
    """Every hint that arrived before the sentinel committed after them."""
    seen: list[str] = []
    while (payload := await asyncio.wait_for(received.get(), 5)) != "sentinel":
        seen.append(payload)
    return seen


async def test_publishing_a_benchmark_sends_its_hint_and_a_touch_does_not(
    isolated_engine, hints
) -> None:
    """A real publish and unpublish announce `benchmark:<id>`; a change to
    `updated_at` alone announces nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    benchmark_id = uuid4()
    async with factory() as session:
        session.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await session.flush()
        session.add(
            CustomBenchmark(
                benchmark_id=benchmark_id,
                owner_id="owner",
                name="Hints",
                domain_keys=["software"],
                capability_keys=["coding"],
                taxonomy_version="v1",
            )
        )
        await session.commit()
    announce = sa.text("SELECT pg_notify(:channel, 'sentinel')")

    async def run(statement: str) -> list[str]:
        """Commit one statement, then a sentinel, and return what arrived between."""
        async with factory() as session:
            await session.execute(sa.text(statement), {"id": benchmark_id})
            await session.commit()
            await session.execute(announce, {"channel": COMMAND_CHANNEL})
            await session.commit()
        return await _until_sentinel(hints)

    # The insert and the first sentinel are drained before the cases below.
    await _until_sentinel_after_setup(factory, hints)
    assert (
        await run(
            "UPDATE custom_benchmarks SET updated_at = now() WHERE benchmark_id = :id"
        )
        == []
    )
    assert await run(
        "UPDATE custom_benchmarks SET visibility = 'public', published_at = now() "
        "WHERE benchmark_id = :id"
    ) == [f"benchmark:{benchmark_id}"]
    assert await run(
        "UPDATE custom_benchmarks SET visibility = 'private', published_at = NULL "
        "WHERE benchmark_id = :id"
    ) == [f"benchmark:{benchmark_id}"]


async def _until_sentinel_after_setup(factory, hints) -> None:
    """Drain what creating the rows announced."""
    async with factory() as session:
        await session.execute(
            sa.text("SELECT pg_notify(:channel, 'sentinel')"),
            {"channel": COMMAND_CHANNEL},
        )
        await session.commit()
    await _until_sentinel(hints)


async def test_a_task_share_edit_change_is_watched(isolated_engine) -> None:
    """`can_edit` joins the watched columns of `task_shares`, as it is of benchmark
    shares: a demotion from editor changes who may keep a draft stream."""
    async with isolated_engine.connect() as connection:
        definitions = {
            table: await connection.scalar(
                sa.text(
                    "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
                    "WHERE tgname = 'task_qa_auth_update' "
                    "AND tgrelid = CAST(:t AS regclass)"
                ),
                {"t": table},
            )
            for table in ("task_shares", "custom_benchmarks")
        }
    assert "can_edit" in definitions["task_shares"]
    assert "visibility" in definitions["custom_benchmarks"]
