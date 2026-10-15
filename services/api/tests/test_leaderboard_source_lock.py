"""Settings saves serialize source membership with task deletion."""

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import OWNER, _benchmark

from ge_api.db.tables import User
from ge_api.schemas import BenchmarkLeaderboardSettingsWrite
from ge_api.services import leaderboard_settings
from ge_api.services.custom_benchmarks import load_owned
from ge_api.services.task_deletion import _shrink_run_groups
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("previous_source", [False, True])
async def test_source_membership_locked_before_validation_and_until_commit(
    isolated_engine, monkeypatch, previous_source
):
    """Both the saved and newly selected source stay stable through retention."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 2)
        group = await _launch(seed, benchmark, tasks, tasks)
        if previous_source:
            benchmark.leaderboard_source_group_id = group.group_id
        await seed.commit()
        current = await leaderboard_settings.read_settings(
            seed, benchmark, principal, source_group_id=group.group_id
        )
        body = BenchmarkLeaderboardSettingsWrite(
            version=current.version,
            task_ids=None,
            source_group_id=None if previous_source else group.group_id,
            source_version=None if previous_source else current.run_groups[0].version,
        )

    async with factory() as saving, factory() as deleting:
        locked = await load_owned(
            saving, principal, benchmark.benchmark_id, for_update=True
        )
        original_read = leaderboard_settings.read_settings

        async def assert_source_locked():
            """Exercise the same group lock used by task deletion."""
            await deleting.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
            try:
                with pytest.raises(DBAPIError, match="lock timeout"):
                    await _shrink_run_groups(deleting, tasks[0].task_id)
            finally:
                await deleting.rollback()

        async def read_with_competing_deletion(*args, **kwargs):
            """Membership must already be protected before validation reads it."""
            await assert_source_locked()
            return await original_read(*args, **kwargs)

        monkeypatch.setattr(
            leaderboard_settings, "read_settings", read_with_competing_deletion
        )
        await leaderboard_settings.write_settings(saving, locked, body, principal)
        await assert_source_locked()
        await saving.commit()
        await deleting.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
        await _shrink_run_groups(deleting, tasks[0].task_id)
        await deleting.rollback()
