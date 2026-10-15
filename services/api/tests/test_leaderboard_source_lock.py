"""Settings saves serialize source membership with task deletion."""

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _slot_revision

from ge_api.db.tables import RunGroupTaskRevision, TaskDraft, User
from ge_api.schemas import BenchmarkLeaderboardSettingsWrite
from ge_api.services import draft_deletion, leaderboard_settings
from ge_api.services.custom_benchmarks import CustomBenchmarkConflict, load_owned
from ge_api.services.task_deletion import _shrink_run_groups
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("previous_source", [False, True])
@pytest.mark.parametrize(
    "mutation,deletion_first", [("task", False), ("draft", False), ("draft", True)]
)
async def test_source_membership_locked_before_validation_and_until_commit(
    isolated_engine, monkeypatch, previous_source, mutation, deletion_first
):
    """Both the saved and newly selected source stay stable through retention."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 2)
        group = await _launch(seed, benchmark, tasks, tasks)
        draft_id = None
        if mutation == "draft":
            await _slot_revision(seed, group, tasks[0])
            draft_id = await seed.scalar(
                sa.select(RunGroupTaskRevision.draft_id).where(
                    RunGroupTaskRevision.group_id == group.group_id
                )
            )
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

        async def mutate_source():
            """Exercise both concrete source mutation routes on another connection."""
            if mutation == "draft":
                draft = await deleting.get(TaskDraft, draft_id)
                await draft_deletion._remove(deleting, draft, [])
            else:
                await _shrink_run_groups(deleting, tasks[0].task_id)

        if deletion_first:
            await mutate_source()
            await saving.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await leaderboard_settings.write_settings(
                    saving, locked, body, principal
                )
            await saving.rollback()
            await deleting.commit()
            locked = await load_owned(
                saving, principal, benchmark.benchmark_id, for_update=True
            )
            with pytest.raises(CustomBenchmarkConflict, match="changed"):
                await leaderboard_settings.write_settings(
                    saving, locked, body, principal
                )
            return

        async def assert_source_locked():
            """Require competing task or draft deletion to wait for the settings commit."""
            await deleting.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
            try:
                with pytest.raises(DBAPIError, match="lock timeout"):
                    await mutate_source()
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
        await mutate_source()
        await deleting.rollback()
