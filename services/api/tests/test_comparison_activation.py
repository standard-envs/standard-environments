"""Activation waits for source writes that ran without comparison invalidation."""

import asyncio
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_lifecycle import _admit
from test_comparison_reads import PRINCIPAL, _seed
from test_custom_benchmark_rounds_api import OWNER

from ge_api.db.tables import ComparisonRead, TrialReward, User
from ge_api.services.comparison_reads import prepare_comparison_once
from ge_core.ports.identity import Role


async def test_activation_waits_for_disabled_reward_write_before_publication(
    isolated_engine,
):
    """A disabled source writer cannot commit after activation's first ready page."""
    factory = async_sessionmaker(
        bind=isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        benchmark, _task, _group, _job, trial = await _seed(seed)
        benchmark_id, trial_id = benchmark.benchmark_id, trial.trial_id
    async with factory() as writer, isolated_engine.connect() as activation:
        await writer.begin()
        await writer.execute(
            sa.update(TrialReward)
            .where(TrialReward.trial_id == trial_id)
            .values(value=0.75)
        )
        pid = await activation.scalar(sa.text("SELECT pg_backend_pid()"))
        activating = asyncio.create_task(
            activation.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
        )
        blocked = False
        try:
            async with asyncio.timeout(10), isolated_engine.connect() as observer:
                while not activating.done():
                    blocked = bool(
                        await observer.scalar(
                            sa.text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                            {"pid": pid},
                        )
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0.01)
            if not blocked:
                await activating
                await activation.commit()
                await _admit(factory, benchmark_id)
                assert await prepare_comparison_once(
                    factory, AsyncMock(return_value=PRINCIPAL)
                )
            await writer.commit()
            await asyncio.wait_for(activating, timeout=10)
            locked = set(
                await activation.scalars(
                    sa.text(
                        "SELECT c.relname FROM pg_locks l "
                        "JOIN pg_class c ON c.oid=l.relation "
                        "WHERE l.pid=:pid AND l.mode='ShareRowExclusiveLock' "
                        "AND l.granted"
                    ),
                    {"pid": pid},
                )
            )
            await activation.commit()
            if blocked:
                await _admit(factory, benchmark_id)
                assert await prepare_comparison_once(
                    factory, AsyncMock(return_value=PRINCIPAL)
                )
        finally:
            await writer.rollback()
            if not activating.done():
                activating.cancel()
            await asyncio.gather(activating, return_exceptions=True)
    async with factory() as session:
        row = await session.scalar(sa.select(ComparisonRead))
        assert row.state == "ready"
        assert row.document["page"]["items"][0]["evidence"][0]["score"] == 0.75
    migrations = Path(__file__).parents[1] / "migrations" / "versions"
    comparison = run_path(str(migrations / "20261019_comparison_reads.py"))
    authorization = run_path(str(migrations / "20261018_sync_reads.py"))
    assert locked >= set(comparison["SOURCES"]) | set(
        authorization["AUTHORIZATION_SOURCES"]
    )
    assert blocked, "activation passed an uncommitted disabled source write"


async def test_migration_round_trip_restores_activation_source_barriers(
    isolated_engine,
):
    """Restore authorization locks on downgrade, comparison locks on upgrade, and the
    stored-outcome, queue and stored-page locks with the revisions that dirty
    comparisons."""
    migrations = Path(__file__).parents[1] / "migrations" / "versions"
    comparison = run_path(str(migrations / "20261019_comparison_reads.py"))
    authorization = run_path(str(migrations / "20261018_sync_reads.py"))
    stored = run_path(str(migrations / "20261021_stored_leaderboard_reads.py"))
    queue = run_path(str(migrations / "20261022_in_transaction_scores.py"))
    page = run_path(str(migrations / "20261027_stored_leaderboard_page.py"))
    stored_sources = (stored["OUTCOME_SOURCE"][0], stored["STATE_SOURCE"])
    queue_sources = (stored["OUTCOME_SOURCE"][0], queue["QUEUE_TABLE"])
    definition = sa.text(
        "SELECT pg_get_functiondef("
        "'set_sync_authorization_enabled(boolean)'::regprocedure)"
    )
    original_sources = tuple(authorization["AUTHORIZATION_SOURCES"])
    combined_sources = tuple(dict.fromkeys((*original_sources, *comparison["SOURCES"])))

    def round_trip(connection):
        """Inspect activation's installed barrier before and after this revision."""
        with Operations.context(MigrationContext.configure(connection)):
            page["downgrade"]()
            assert (
                f"LOCK TABLE {','.join((*combined_sources, *queue_sources))} "
                "IN SHARE ROW EXCLUSIVE MODE;" in connection.scalar(definition)
            )
            queue["downgrade"]()
            assert (
                f"LOCK TABLE {','.join((*combined_sources, *stored_sources))} "
                "IN SHARE ROW EXCLUSIVE MODE;" in connection.scalar(definition)
            )
            stored["downgrade"]()
            assert (
                f"LOCK TABLE {','.join(combined_sources)} IN SHARE ROW EXCLUSIVE MODE;"
                in connection.scalar(definition)
            )
            comparison["downgrade"]()
            assert (
                f"LOCK TABLE {','.join(original_sources)} IN SHARE ROW EXCLUSIVE MODE;"
                in connection.scalar(definition)
            )
            comparison["upgrade"]()
            assert (
                f"LOCK TABLE {','.join(combined_sources)} IN SHARE ROW EXCLUSIVE MODE;"
                in connection.scalar(definition)
            )
            stored["upgrade"]()
            assert (
                f"LOCK TABLE {','.join((*combined_sources, *stored_sources))} "
                "IN SHARE ROW EXCLUSIVE MODE;" in connection.scalar(definition)
            )
            queue["upgrade"]()
            assert (
                f"LOCK TABLE {','.join((*combined_sources, *queue_sources))} "
                "IN SHARE ROW EXCLUSIVE MODE;" in connection.scalar(definition)
            )
            page["upgrade"]()
            assert (
                f"LOCK TABLE {','.join((*combined_sources, *queue_sources))},"
                f"{page['STORED']} IN SHARE ROW EXCLUSIVE MODE;"
                in connection.scalar(definition)
            )

    async with isolated_engine.begin() as connection:
        await connection.run_sync(round_trip)
