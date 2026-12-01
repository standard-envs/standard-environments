"""Moving a fork marks each affected benchmark without per-benchmark query growth."""

import asyncio
from uuid import UUID, uuid4

import sqlalchemy as sa
from analyze_board_marks_support import _statements
from benchmark_sharing_authoring_locks_support import _wait_locked
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _digest
from leaderboard_groups_support import store_groups
from sqlalchemy.ext.asyncio import async_sessionmaker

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
    User,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services import analyze_stats
from ge_api.services.analyze_parts import DATA, DEFINITION, SCORE, marks_of
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.analyze_stats import mark_member_boards_batch
from ge_api.services.custom_benchmarks import repoint_members
from ge_api.services.lock_order import forget_for_harness
from ge_api.testing import drain_score_queue
from ge_core.ports.identity import Principal, Role


def _saved(tasks) -> dict:
    """A saved group comparing these tasks, as the group save writes it."""
    return {
        "group_id": str(uuid4()),
        "name": "Saved group",
        "legacy": False,
        "task_ids": [str(task.task_id) for task in tasks],
        "run_group_ids": None,
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
    }


class Visited(list):
    """A benchmark's stored group definitions, counting each one a reader visits."""

    visits = 0

    def __iter__(self):
        """Every definition, each counted as visited."""
        for definition in super().__iter__():
            self.visits += 1
            yield definition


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


async def test_repoint_and_score_mark_two_owners_without_deadlock(
    isolated_engine, monkeypatch
):
    """A score's owner order cannot cross a repoint's model-board order."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        old, new, benchmarks = await _memberships(seed, 2)
        owners = sorted(benchmark.benchmark_id for benchmark in benchmarks)
        for owner, board_id in zip(owners, (UUID(int=2), UUID(int=1)), strict=True):
            setting = await seed.scalar(
                sa.select(LeaderboardModelSettings).where(
                    LeaderboardModelSettings.custom_benchmark_id == owner
                )
            )
            assert setting is not None
            seed.add(
                AnalyzeModelStats(
                    settings_id=setting.id,
                    benchmark_id=owner,
                    board_id=board_id,
                    trial_ids=[],
                    run_group_ids=[],
                )
            )
        old_id, new_id = old.task_id, new.task_id
        family = (old.org, old.name)
        await seed.commit()

    reached_second, continue_score = asyncio.Event(), asyncio.Event()
    original = analyze_stats.mark_model_settings_of

    async def paused(session, kind, held, *args, **kwargs):
        """Pause the score after its group-board marks, before both owners' setups."""
        # Review (pre-push, this no longer pauses between two owners' marks) kept: one
        # sorted `mark_boards` writes every owner's boards, so no such point exists;
        # with `lock_owners` skipped this test goes red, so it still guards lock order.
        if (
            session is score_session
            and kind == "benchmark"
            and set(owners) <= set(held)
        ):
            reached_second.set()
            await continue_score.wait()
        return await original(session, kind, held, *args, **kwargs)

    monkeypatch.setattr(analyze_stats, "mark_model_settings_of", paused)
    async with factory() as score_session, factory() as fork, factory() as observer:
        pid = await fork.scalar(sa.text("SELECT pg_backend_pid()"))

        async def mark_score():
            """Commit the score after marking its owners."""
            owners_marked = await analyze_stats.mark_family_boards(
                score_session, {family}, SCORE
            )
            await score_session.commit()
            return owners_marked

        score = asyncio.create_task(mark_score())
        pending = None
        try:
            await asyncio.wait_for(reached_second.wait(), 20)
            old = await fork.get_one(Task, old_id)
            new = await fork.get_one(Task, new_id)
            pending = asyncio.create_task(
                repoint_members(
                    fork, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), old, new
                )
            )
            await _wait_locked(observer, pid, pending)
            continue_score.set()
            marked, _ = await asyncio.wait_for(asyncio.gather(score, pending), 20)
            assert {("benchmark", owner) for owner in owners}.issubset(marked)
        finally:
            continue_score.set()
            for task in (score, pending):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (score, pending) if task is not None),
                return_exceptions=True,
            )
            await score_session.rollback()
            await fork.rollback()
            await observer.rollback()


async def test_repoint_batches_board_marks_and_preserves_each_owner(session, users):
    """Five equivalent benchmarks need a fixed query budget and every expected mark."""
    counts = []
    for count in (1, 5):
        old, new, benchmarks = await _memberships(session, count)
        # The seed committed and its worker drain ran, so the window holds the repoint.
        await drain_score_queue(session, rebuild=False)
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


async def test_batch_marks_read_the_saved_groups_once(session, users):
    """The batch reads each owner's saved groups once and orders every board by it."""
    old, _, benchmarks = await _memberships(session, 2)
    await drain_score_queue(session, rebuild=False)
    ids = [benchmark.benchmark_id for benchmark in benchmarks]
    with _statements(session) as statements:
        await mark_member_boards_batch(session, ids, {old.task_id: (old.org, old.name)})
    reads = [
        statement
        for statement in statements
        if statement.lstrip().startswith("SELECT")
        and "leaderboard_groups.definition" in statement
    ]
    assert len(reads) == 1, reads


async def test_batch_marks_a_group_with_more_task_ids_than_asyncpg_bind_limit(
    session, users
):
    """Retained task identities can exceed the driver's expanded-parameter limit."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    group = LeaderboardComparisonGroup(
        group_id=uuid4(),
        name="Large saved group",
        task_ids=[task.task_id, *(uuid4() for _ in range(32768))],
    )
    session.add(
        LeaderboardGroup(
            group_id=group.group_id,
            custom_benchmark_id=benchmark.benchmark_id,
            kind="benchmark",
            position=0,
            definition=group.model_dump(mode="json"),
        )
    )
    await session.flush()
    await mark_member_boards_batch(
        session, [benchmark.benchmark_id], {task.task_id: (task.org, task.name)}
    )
    board = await session.scalar(
        sa.select(AnalyzeGroupStats.board_id).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id == group.group_id,
        )
    )
    assert board is not None
    assert (await marks_of(session, [board]))[board][1] == DEFINITION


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
    # The seed committed and its worker drain ran, so only the repoint can mark.
    await drain_score_queue(session, rebuild=False)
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


async def _member_visits(session, monkeypatch, groups: int) -> int:
    """How many stored definitions one batch mark visits over a benchmark saving
    *groups* groups of one task each, after checking it marks only the changed one."""
    benchmark, tasks = await _benchmark(session, groups)
    await store_groups(session, benchmark, [_saved([task]) for task in tasks])
    real = analyze_stats._member_group_definitions
    read: list[Visited] = []

    async def counted(session, owners):
        """The real definitions, each owner's counted as visited."""
        found = {
            owner: Visited(d) for owner, d in (await real(session, owners)).items()
        }
        read.extend(found.values())
        return found

    changed = {uuid4(): (tasks[0].org, tasks[0].name)}
    with monkeypatch.context() as patch:
        patch.setattr(analyze_stats, "_member_group_definitions", counted)
        await mark_member_boards_batch(session, [benchmark.benchmark_id], changed)
    rows = (
        await session.execute(
            sa.select(AnalyzeGroupStats.group_id, AnalyzeGroupStats.board_id).where(
                AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
            )
        )
    ).all()
    stored = await session.scalars(
        sa.select(LeaderboardGroup.group_id)
        .where(LeaderboardGroup.custom_benchmark_id == benchmark.benchmark_id)
        .order_by(LeaderboardGroup.position)
    )
    assert {group for group, _ in rows} == {next(iter(stored))}
    marked = await marks_of(session, [board for _, board in rows])
    assert {why for _, why in marked.values()} == {DEFINITION} and len(marked) == 1
    return sum(definitions.visits for definitions in read)


async def test_batch_marks_visit_each_saved_definition_a_fixed_number_of_times(
    session, users, monkeypatch
):
    """Four times the saved groups visit four times their stored definitions, and only
    the group over the changed family is marked, at either size."""
    few = await _member_visits(session, monkeypatch, 10)
    forget_for_harness(session)  # stands in for the first batch's commit
    many = await _member_visits(session, monkeypatch, 40)
    assert few >= 10
    assert many <= 4 * few, (few, many)
