"""Moving a fork marks each affected benchmark without per-benchmark query growth."""

from uuid import uuid4

import sqlalchemy as sa
from test_analyze_board_marks import _statements
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _digest

from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardGroup,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    Task,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services.analyze_parts import DATA, DEFINITION, marks_of
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.custom_benchmarks import repoint_members
from ge_core.ports.identity import Principal, Role


async def _memberships(session, count):
    """Create matching saved groups and a model setup on each benchmark."""
    first, tasks = await _benchmark(session, 1)
    old = tasks[0]
    new = Task(
        org=old.org,
        name=old.name,
        version=2,
        digest=_digest(f"new-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Updated task",
    )
    session.add(new)
    benchmarks = [first]
    for _ in range(count - 1):
        benchmark = CustomBenchmark(
            owner_id=OWNER,
            name=f"batch-{uuid4().hex}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        session.add(benchmark)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=old.task_id,
                task_digest=old.digest,
            )
        )
        benchmarks.append(benchmark)
    await session.flush()
    for benchmark in benchmarks:
        for position in range(2):
            group = LeaderboardComparisonGroup(
                group_id=uuid4(), name=f"Group {position}", task_ids=[old.task_id]
            )
            session.add(
                LeaderboardGroup(
                    group_id=group.group_id,
                    custom_benchmark_id=benchmark.benchmark_id,
                    kind="benchmark",
                    position=position,
                    definition=group.model_dump(mode="json"),
                )
            )
        settings = LeaderboardModelSettings(
            custom_benchmark_id=benchmark.benchmark_id,
            kind="benchmark",
            definition={
                "task_ids": [str(old.task_id)],
                "task_families": {str(old.task_id): [old.org, old.name]},
                "follows_members": True,
            },
            dirty=False,
        )
        session.add(settings)
        await session.flush()
        model = LeaderboardModelGroupDefinition(
            group_id=uuid4(),
            name="model",
            model_provider="openai",
            model_name="model-a",
            reasoning_effort="high",
            task_version_from=1,
            task_version_to=1,
            harness_versions={"codex": ["1.0.0"]},
        )
        session.add(
            LeaderboardModelGroup(
                settings_id=settings.id,
                group_id=model.group_id,
                position=0,
                definition=model.model_dump(mode="json"),
            )
        )
        session.add(
            AnalyzeJudgeStats(
                benchmark_id=benchmark.benchmark_id, trial_ids=[], run_group_ids=[]
            )
        )
    await session.flush()
    return old, new, benchmarks


async def test_repoint_batches_board_marks_and_preserves_each_owner(session, users):
    """Five equivalent benchmarks need a fixed query budget and every expected mark."""
    counts = []
    for count in (1, 5):
        old, new, benchmarks = await _memberships(session, count)
        ids = {benchmark.benchmark_id for benchmark in benchmarks}
        session.sync_session.info.pop(REBUILD_KEY, None)
        with _statements(session) as statements:
            await repoint_members(
                session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), old, new
            )
        counts.append(len(statements))
        assert session.sync_session.info[REBUILD_KEY] == {
            ("benchmark", benchmark_id) for benchmark_id in ids
        }
        members = list(
            await session.scalars(
                sa.select(CustomBenchmarkTask.task_id).where(
                    CustomBenchmarkTask.benchmark_id.in_(ids)
                )
            )
        )
        assert members == [new.task_id] * count
        dirty = list(
            await session.scalars(
                sa.select(LeaderboardModelSettings.dirty).where(
                    LeaderboardModelSettings.custom_benchmark_id.in_(ids)
                )
            )
        )
        assert dirty == [True] * count
        group_boards = list(
            await session.scalars(
                sa.select(AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.benchmark_id.in_(ids)
                )
            )
        )
        setup_boards = list(
            await session.scalars(
                sa.select(AnalyzeModelStats.board_id).where(
                    AnalyzeModelStats.benchmark_id.in_(ids)
                )
            )
        )
        judge_boards = list(
            await session.scalars(
                sa.select(AnalyzeJudgeStats.board_id).where(
                    AnalyzeJudgeStats.benchmark_id.in_(ids)
                )
            )
        )
        assert (len(group_boards), len(setup_boards), len(judge_boards)) == (
            2 * count,
            count,
            count,
        )
        marked = await marks_of(session, group_boards + setup_boards + judge_boards)
        assert all(
            marked[board][1] == DEFINITION for board in group_boards + setup_boards
        )
        assert all(marked[board][1] == DATA for board in judge_boards)
    print(f"repoint statements for 1 and 5 benchmarks: {counts}")
    assert counts[1] <= counts[0] + 8, counts


async def test_repoint_keeps_unrelated_saved_group_boards_unmarked(session, users):
    """A group naming an unrelated family keeps its existing unmarked board."""
    old, new, benchmarks = await _memberships(session, 5)
    unrelated = Task(
        org=OWNER,
        name=f"other-{uuid4().hex}",
        version=1,
        digest=_digest(f"other-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Another task",
    )
    session.add(unrelated)
    await session.flush()
    untouched = []
    for benchmark in benchmarks:
        group = LeaderboardComparisonGroup(
            group_id=uuid4(), name="Unrelated", task_ids=[unrelated.task_id]
        )
        session.add(
            LeaderboardGroup(
                group_id=group.group_id,
                custom_benchmark_id=benchmark.benchmark_id,
                kind="benchmark",
                position=2,
                definition=group.model_dump(mode="json"),
            )
        )
        board = AnalyzeGroupStats(
            benchmark_id=benchmark.benchmark_id,
            group_id=group.group_id,
            partition_id="",
            group_position=2,
            trial_ids=[],
            run_group_ids=[],
        )
        session.add(board)
        await session.flush()
        untouched.append(board.board_id)
    await repoint_members(
        session, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), old, new
    )
    assert await marks_of(session, untouched) == {}
    assert await session.scalar(
        sa.select(sa.func.count())
        .select_from(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.board_id.in_(untouched))
    ) == len(untouched)
