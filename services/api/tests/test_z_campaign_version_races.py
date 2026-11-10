"""A pushed version and a campaign's claims, on two real connections: a push waits for
a join holding the campaign, and a start's pin waits for a push moving its members."""

from __future__ import annotations

import asyncio
from argparse import Namespace
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    User,
)
from ge_api.schemas import RunGroupLaunchRequest
from ge_api.services.bundles import ingest_bundle
from ge_api.services.campaigns import CampaignSource, _hold_open, _Join, _pinned
from ge_api.services.private_versions import follow_pushed_version
from ge_api.testing import API_ROOT, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

ADMIN = Principal(user_id=f"race-admin-{uuid4().hex}", role=Role.ADMIN)


@pytest.fixture
async def race_sessions(database_url: str) -> AsyncIterator[async_sessionmaker]:
    """Sessions on a database of their own, so each commit is real and seen by the
    other connection, as two API workers see one another."""
    from alembic import command
    from alembic.config import Config

    name = f"ge_campaign_race_{uuid4().hex}"
    source = sa.engine.make_url(database_url)
    admin = create_async_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=sa.pool.NullPool,
    )
    race_url = source.set(database=name)
    engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)

    def migrate() -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        sync_url = race_url.render_as_string(hide_password=False)
        config.cmd_opts = Namespace(
            x=[f"url={sync_url.replace('+asyncpg', '+psycopg')}"]
        )
        command.upgrade(config, "head")

    async with admin.connect() as connection:
        await connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
    try:
        await asyncio.to_thread(migrate)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.exec_driver_sql(
                f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'
            )
        await admin.dispose()


async def _version(
    session: AsyncSession, storage, tmp_path: Path, name: str, text: str
):
    """Ingest a version of *name* as the admin pushes one, made private as
    production's Community members are."""
    root = write_bundle(tmp_path / f"{name}-{uuid4().hex}", name=f"race/{name}")
    (root / "instruction.md").write_text(text)
    result = await ingest_bundle(session, storage, ADMIN, root)
    result.task.visibility = TaskVisibility.PRIVATE
    return result


async def _community(factory, storage, tmp_path: Path, status: str, *, pinned: bool):
    """A published benchmark of two private tasks and a campaign on it in *status*,
    with its tiles pinned open unless a start has yet to pin them."""
    async with factory() as setup:
        setup.add(User(user_id=ADMIN.user_id, role=Role.ADMIN))
        await setup.flush()
        tasks = [
            (await _version(setup, storage, tmp_path, name, "First version.\n")).task
            for name in ("tile", "other")
        ]
        benchmark = CustomBenchmark(
            owner_id=ADMIN.user_id,
            name="Race community",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
            visibility="public",
            published_at=datetime.now(UTC),
        )
        setup.add(benchmark)
        await setup.flush()
        setup.add_all(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
            for ordinal, task in enumerate(tasks)
        )
        campaign = Campaign(
            custom_benchmark_id=benchmark.benchmark_id,
            started_by=ADMIN.user_id,
            status=status,
            setup={},
            harness="claude-code",
            harness_version="1.0.0",
            provider="anthropic",
            model="claude-sonnet-5-5",
            task_total=len(tasks),
        )
        setup.add(campaign)
        await setup.flush()
        if pinned:
            setup.add_all(
                CampaignTask(
                    campaign_id=campaign.campaign_id,
                    task_id=task.task_id,
                    ordinal=ordinal,
                    task_name=task.name,
                    state="open",
                )
                for ordinal, task in enumerate(tasks)
            )
        await setup.commit()
        return campaign.campaign_id, benchmark.benchmark_id, tasks


def _join(campaign_id: UUID, benchmark_id: UUID) -> _Join:
    """The join `start_campaign` builds; the pin and its lock read only its campaign."""
    return _Join(
        campaign_id=campaign_id,
        source=CampaignSource(custom_benchmark_id=benchmark_id),
        task_total=2,
        key="race",
        from_ordinal=0,
        to_ordinal=1,
        harness="claude-code",
        version="1.0.0",
        provider="anthropic",
        model="claude-sonnet-5-5",
        run=RunGroupLaunchRequest.model_construct(),
    )


async def _waits_on_a_lock(observer: AsyncSession, pid: int) -> bool:
    """Whether backend *pid* is waiting on a lock, within about a second."""
    for _ in range(100):
        wait = await observer.scalar(
            sa.text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
            {"pid": pid},
        )
        if wait == "Lock":
            return True
        await asyncio.sleep(0.01)
    return False


async def _tiles(session: AsyncSession, campaign_id: UUID) -> list[tuple[UUID, str]]:
    """The campaign's (task, state) per tile, in order, as committed."""
    rows = await session.execute(
        sa.select(CampaignTask.task_id, CampaignTask.state)
        .where(CampaignTask.campaign_id == campaign_id)
        .order_by(CampaignTask.ordinal)
    )
    return [tuple(row) for row in rows]


async def _push(session: AsyncSession, storage, tmp_path: Path) -> Task:
    """Push a fix of `race/tile` as `POST /bundles` does: index, then follow."""
    pushed = await _version(session, storage, tmp_path, "tile", "A fixed version.\n")
    assert pushed.created
    await follow_pushed_version(session, ADMIN, pushed.task)
    return pushed.task


async def test_a_push_waits_for_a_join_holding_the_campaign(
    race_sessions, bundle_storage, tmp_path
) -> None:
    """A join holds the campaign while it claims, so a push moving an open tile waits
    for that commit; a claim can never read a tile the push has moved under it."""
    campaign_id, benchmark_id, tasks = await _community(
        race_sessions, bundle_storage, tmp_path, "open", pinned=True
    )
    async with (
        race_sessions() as join,
        race_sessions() as push,
        race_sessions() as seen,
    ):
        await _hold_open(join, _join(campaign_id, benchmark_id))
        pid = await push.scalar(sa.text("SELECT pg_backend_pid()"))
        pushing = asyncio.create_task(_push(push, bundle_storage, tmp_path))
        try:
            assert await _waits_on_a_lock(seen, pid), (
                "the push never waited for the join"
            )
        finally:
            await join.commit()
        fixed = await pushing
        await push.commit()
        assert await _tiles(seen, campaign_id) == [
            (fixed.task_id, "open"),
            (tasks[1].task_id, "open"),
        ]


async def test_a_start_pins_after_a_push_moving_its_members(
    race_sessions, bundle_storage, tmp_path
) -> None:
    """A start holds its campaign before copying members, so a push still moving
    them makes the pin wait, and the new tile runs the pushed version."""
    campaign_id, benchmark_id, tasks = await _community(
        race_sessions, bundle_storage, tmp_path, "starting", pinned=False
    )
    async with (
        race_sessions() as push,
        race_sessions() as start,
        race_sessions() as seen,
    ):
        fixed = await _push(push, bundle_storage, tmp_path)
        pid = await start.scalar(sa.text("SELECT pg_backend_pid()"))
        pinning = asyncio.create_task(
            _pinned(start, _join(campaign_id, benchmark_id), benchmark_id)
        )
        try:
            assert await _waits_on_a_lock(seen, pid), (
                "the pin never waited for the push"
            )
        finally:
            await push.commit()
        await pinning
        await start.commit()
        assert await _tiles(seen, campaign_id) == [
            (fixed.task_id, "open"),
            (tasks[1].task_id, "open"),
        ]
