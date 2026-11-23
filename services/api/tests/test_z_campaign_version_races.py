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
from ge_api.services import campaign_reconcile
from ge_api.services.bundles import ingest_bundle
from ge_api.services.campaign_cells import follow_new_versions, open_cell
from ge_api.services.campaigns import (
    CampaignSource,
    _hold_open,
    _Join,
    _pinned,
    adopt_scored,
)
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

    name = f"ge_test_campaign_race_{uuid4().hex}"
    source = sa.engine.make_url(database_url)
    admin = create_async_engine(
        source.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=sa.pool.NullPool,
    )
    race_url = source.set(database=name)
    engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)

    def migrate() -> None:
        """Upgrade the new database to the Alembic head over a sync driver."""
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
            # Reviewed 2026-11-23: a wait for backends still listed after close was
            # not added. Both engines are disposed before this plain DROP, the race
            # file passed and dropped the databases it created, and a live session
            # still makes ordinary DROP fail on purpose. FORCE stays out.
            await connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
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


async def _fails_on_a_held_lock(session: AsyncSession, step) -> bool:
    """Whether *step* on *session* hits a lock another connection holds, waiting at
    most a third of a second for it; the session is rolled back either way."""
    await session.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
    try:
        await step()
    except sa.exc.DBAPIError as exc:
        if "lock timeout" not in str(exc):
            raise
        return True
    finally:
        await session.rollback()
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
    async with race_sessions() as join, race_sessions() as push:
        await _hold_open(join, _join(campaign_id, benchmark_id))
        blocked = await _fails_on_a_held_lock(
            push, lambda: _push(push, bundle_storage, tmp_path)
        )
        await join.commit()
        assert blocked, "the push never waited for the join"
        fixed = await _push(push, bundle_storage, tmp_path)
        await push.commit()
        assert await _tiles(push, campaign_id) == [
            (fixed.task_id, "open"),
            (tasks[1].task_id, "open"),
        ]


async def test_a_push_waits_for_an_adoption_holding_the_campaign(
    race_sessions, bundle_storage, tmp_path
) -> None:
    """Adopting outside scores holds the campaign from its read to its commit, so a
    push cannot move an open tile between that read and the tile the carry writes."""
    campaign_id, _, _ = await _community(
        race_sessions, bundle_storage, tmp_path, "open", pinned=True
    )
    async with race_sessions() as sweep, race_sessions() as push:
        await adopt_scored(sweep, {campaign_id})
        blocked = await _fails_on_a_held_lock(
            push, lambda: _push(push, bundle_storage, tmp_path)
        )
        await sweep.commit()
        assert blocked, "the push never waited for the adoption"


async def test_the_sweep_holds_its_campaigns_before_any_tile(
    race_sessions, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A push locks the campaign and then its open tiles, so the sweep takes the
    campaign first too: holding a tile while waiting for the campaign would deadlock."""
    await _community(race_sessions, bundle_storage, tmp_path, "open", pinned=True)
    reached: list[str] = []

    async def _tiles_first(session: AsyncSession) -> set[UUID]:
        """Record that the pass reached its first tile-locking step."""
        reached.append("tiles")
        return set()

    monkeypatch.setattr(campaign_reconcile, "_repair_cells", _tiles_first)
    async with race_sessions() as push, race_sessions() as sweep:
        await _push(push, bundle_storage, tmp_path)
        blocked = await _fails_on_a_held_lock(
            sweep, lambda: campaign_reconcile.reconcile_campaigns(sweep)
        )
        await push.rollback()
        assert blocked, "the sweep never waited for the push"
        assert reached == [], "the sweep locked tiles before its campaigns"


async def test_a_start_pins_after_a_push_moving_its_members(
    race_sessions, bundle_storage, tmp_path
) -> None:
    """A start holds its campaign before copying members, so a push still moving
    them makes the pin wait, and the new tile runs the pushed version."""
    campaign_id, benchmark_id, tasks = await _community(
        race_sessions, bundle_storage, tmp_path, "starting", pinned=False
    )
    join = _join(campaign_id, benchmark_id)
    async with race_sessions() as push, race_sessions() as start:
        fixed = await _push(push, bundle_storage, tmp_path)
        blocked = await _fails_on_a_held_lock(
            start, lambda: _pinned(start, join, benchmark_id)
        )
        await push.commit()
        assert blocked, "the pin never waited for the push"
        await _pinned(start, join, benchmark_id)
        await start.commit()
        assert await _tiles(start, campaign_id) == [
            (fixed.task_id, "open"),
            (tasks[1].task_id, "open"),
        ]


async def test_a_reopened_tile_takes_no_lock_a_push_holds(
    race_sessions, bundle_storage, tmp_path
) -> None:
    """A task given back while a push holds its campaign is reopened without waiting:
    a reopen locks its tile before any campaign lock, the reverse of a push's order."""
    campaign_id, benchmark_id, tasks = await _community(
        race_sessions, bundle_storage, tmp_path, "open", pinned=True
    )
    async with race_sessions() as setup:
        await setup.execute(
            sa.update(CampaignTask)
            .where(CampaignTask.task_id == tasks[1].task_id)
            .values(
                state="claimed",
                contributor_user_id=ADMIN.user_id,
                claimed_at=datetime.now(UTC),
            )
        )
        await setup.commit()
    tile = (campaign_id, tasks[1].task_id)

    async def reopen() -> None:
        """Give the claimed task back as the reconcile frees an abandoned claim."""
        await reopening.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == campaign_id,
                CampaignTask.task_id == tasks[1].task_id,
            )
            .values(**open_cell(datetime.now(UTC)))
        )
        await follow_new_versions(reopening, [tile])

    async with race_sessions() as push, race_sessions() as reopening:
        await _push(push, bundle_storage, tmp_path)
        blocked = await _fails_on_a_held_lock(reopening, reopen)
        await push.rollback()
        assert not blocked, "the reopen waited on the push's campaign lock"
