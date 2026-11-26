"""Editor catalogs follow current evidence and membership on the next read."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import _round
from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _slot_revision,
)
from test_custom_benchmark_rounds_api import (
    _group as _benchmark_group,
)
from test_dataset_reads_api import _run, _score
from test_leaderboard_model_membership import _dataset
from test_leaderboard_model_refresh import _settings
from test_leaderboard_model_trial_scope import _catalog_trial_insert, _save_audience

from ge_api.db.tables import (
    CustomBenchmarkTask,
    LeaderboardModelSettings,
    RunGroupTask,
    RunGroupTaskRevision,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_rebuild
from ge_api.services import leaderboard_model_groups as groups
from ge_api.testing import setup_page
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

PEOPLE = (ADMIN, OWNER, STRANGER, "membership-other")


async def _seed(factory):
    """Prepare one public page beside three personal setups over public evidence."""
    async with factory() as session:
        session.add_all(
            User(user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR)
            for user in PEOPLE
        )
        await session.flush()
        dataset, tasks = await _dataset(session, count=1)
        tasks[0].contributor_id = OWNER
        await _round(session, tasks, rewards=(0.75,))
        await session.commit()
    async with factory() as session:
        ids = {
            user: (await _save_audience(session, dataset, tasks, user)).row.id
            for user in PEOPLE
        }
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    return dataset, tasks[0], ids


async def _snapshots(factory, ids):
    """Read each setup's rebuild signal past identity maps."""
    async with factory() as session:
        rows = (
            await session.scalars(
                sa.select(LeaderboardModelSettings).where(
                    LeaderboardModelSettings.id.in_(ids.values())
                )
            )
        ).all()
        return {row.id: (row.dirty, row.updated_at) for row in rows}


async def test_new_public_model_updates_every_audiences_catalog(isolated_engine):
    """Eligible public evidence still updates catalogs outside the selected model."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, task, ids = await _seed(factory)
    async with factory() as session:
        job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=OWNER)
        sa.event.listen(session.sync_session, "before_flush", _catalog_trial_insert)
        await _score(session, job, task, seed=uuid4().hex, config_version="1.0.0")
        await session.commit()
    marked = await _snapshots(factory, ids)
    # Every audience's page counts public evidence, personal ones too.
    assert all(marked[ids[user]][0] for user in PEOPLE)
    await analyze_rebuild.rebuild_all_marked(factory)
    async with factory() as session:
        for user in PEOPLE:
            principal = Principal(
                user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR
            )
            context = await groups.model_group_context(
                session,
                groups.ModelGroupOwner(
                    dataset, principal, kind="public" if user == ADMIN else "custom"
                ),
            )
            metadata = await groups.read_model_settings(session, context)
            assert "catalog-only-model" in {
                model.model_name for model in metadata.models
            }
            assert context.row is not None
            assert not context.row.dirty
            assert await setup_page(session, context.row) is not None
            page = await groups.model_group_page(session, context)
            assert page.items[0].mean_score == pytest.approx(0.75)


@pytest.mark.parametrize("source", ["task", "revision"])
async def test_benchmark_membership_removal_reaches_the_next_reader(
    isolated_engine, source
):
    """A removed member is no choice for a shared reader, whatever its run slot or
    slot revision still holds, before or after that slot goes."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        session.add_all(
            User(user_id=user, role=Role.CONTRIBUTOR) for user in (OWNER, STRANGER)
        )
        await session.flush()
        benchmark, tasks = await _benchmark(session, 2)
        for task in tasks:
            task.visibility = TaskVisibility.BENCHMARK
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=False,
            )
        )
        run = await _benchmark_group(session, benchmark, tasks)
        if source == "revision":
            await _slot_revision(session, run, tasks[1])
        await session.execute(
            sa.delete(CustomBenchmarkTask).where(
                CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
                CustomBenchmarkTask.task_id == tasks[1].task_id,
            )
        )
        # Production saves a setup and scores its tasks in separate requests.
        # Review (keep the delete and the save in one transaction) does not hold: one
        # transaction doing both raises LockOrderError at its commit, as here before.
        await session.commit()
        await _settings(session, benchmark, tasks[:1])
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    reader = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    async with factory() as session:
        before = await groups.model_group_context(session, reader)
        assert tasks[1].task_id not in {task.task_id for task in before.tasks}
    async with factory() as session:
        table = RunGroupTask if source == "task" else RunGroupTaskRevision
        await session.execute(
            sa.delete(table).where(
                table.group_id == run.group_id, table.task_id == tasks[1].task_id
            )
        )
        await session.commit()
    async with factory() as session:
        after = await groups.model_group_context(session, reader)
        assert tasks[1].task_id not in {task.task_id for task in after.tasks}
