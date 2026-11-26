"""A judge pairing's first stored row against a member append: the rebuild holds
the owner lock, then its insert needs a key share on the row an append holds."""

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board import _copied, _metric_rows, _scored
from test_custom_benchmark_rounds_api import OWNER, _digest
from test_custom_benchmarks_api import _runnable
from test_rebuild_holds_no_lock import _users
from test_transaction_lock_order import _deadlocks, _waits_on_a_lock

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
    Trial,
    TrialMetricValue,
)
from ge_api.deps import get_session
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_groups import saved_groups
from ge_api.testing import as_user, drain_score_queue

#: The parts of a stored board the judge pairing reads.
_JUDGED = (("tasks",), ("cells",))


async def _evidence(factory, benchmark_id: UUID) -> str:
    """What each group board, task case key and reward row holds, for the failure
    message `_check` raises."""
    try:
        async with factory() as session:
            rows = list(
                await session.execute(
                    sa.select(AnalyzeGroupStats.group_id, AnalyzeGroupStats.board_id)
                    .where(AnalyzeGroupStats.benchmark_id == benchmark_id)
                    .order_by(AnalyzeGroupStats.group_id)
                )
            )
            documents = await analyze_parts.read_documents(
                session, [board for _, board in rows], _JUDGED
            )
            boards = [
                {
                    "group": str(group)[:8],
                    "tasks": [
                        (t["task"], t["case"], t.get("dimensions"))
                        for t in documents.get(board, {}).get("tasks", ())
                    ],
                    "cell_keys": sorted(
                        {c["key"] for c in documents.get(board, {}).get("cells", ())}
                    ),
                }
                for group, board in rows
            ]
            cases = list(
                await session.execute(
                    sa.select(Task.name, Task.case_key)
                    .join(
                        CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id
                    )
                    .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
                    .order_by(Task.name)
                )
            )
            rewards = [
                (str(trial)[:8], model, key, value)
                for trial, model, key, value in await session.execute(
                    sa.select(
                        TrialMetricValue.trial_id,
                        Trial.model_name,
                        TrialMetricValue.metric_key,
                        TrialMetricValue.value,
                    )
                    .join(Trial, Trial.trial_id == TrialMetricValue.trial_id)
                    .where(TrialMetricValue.metric_key.startswith("reward:"))
                    .order_by(Trial.model_name, TrialMetricValue.metric_key)
                )
            ]
    except Exception as error:
        return f"evidence unavailable: {error!r}"
    return (
        f"evidence: boards={boards}\n  task case keys={cases}\n"
        f"  reward:<dimension> rows (trial, model, key, value)={rewards}"
    )


async def _check(ok: object, why: str, factory, benchmark_id: UUID) -> None:
    """Fail the setup with *why* and the evidence of what the benchmark holds."""
    if not ok:
        pytest.fail(f"{why}\n{await _evidence(factory, benchmark_id)}")


async def _judge_row(factory, benchmark_id: UUID):
    """The benchmark's stored judge row, or None."""
    async with factory() as session:
        return await session.get(AnalyzeJudgeStats, benchmark_id)


async def _judged_parts(factory, benchmark_id: UUID) -> bool:
    """Whether every group board holds the tasks and cells the pairing reads."""
    async with factory() as session:
        boards = list(
            await session.scalars(
                sa.select(AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.benchmark_id == benchmark_id
                )
            )
        )
        documents = await analyze_parts.read_documents(session, boards, _JUDGED)
    return bool(boards) and all(
        documents.get(board, {}).get("tasks") and documents.get(board, {}).get("cells")
        for board in boards
    )


async def _save_groups(factory, benchmark_id: UUID) -> None:
    """The group save, as a request of its own: it marks every saved group's board."""
    async with factory() as save:
        target = await save.get(CustomBenchmark, benchmark_id)
        assert target is not None, "setup: the committed benchmark is gone"
        groups = {
            g.group_id
            for g in saved_groups(await benchmark_owner(target).definitions(save))
        }
        await _check(
            groups, "setup: the benchmark has no saved group", factory, benchmark_id
        )
        await analyze_stats.mark_saved_groups(save, target, groups)
        await save.commit()
        boards = set(
            await save.scalars(
                sa.select(AnalyzeGroupStats.group_id).where(
                    AnalyzeGroupStats.benchmark_id == benchmark_id,
                    AnalyzeGroupStats.group_id.in_(groups),
                )
            )
        )
        await _check(
            boards == groups,
            "setup: a saved group has no board row after its save",
            factory,
            benchmark_id,
        )


async def _scene(plain) -> tuple[UUID, UUID, str]:
    """A committed benchmark whose recall and review tasks share one case, only the
    recall grader's reward stored, groups saved, one more owned task; returns ids."""
    async with plain() as seed:
        await _users(seed)
        benchmark, tasks, _ = await _scored(seed)
        await drain_score_queue(seed, rebuild=False)
        tasks[0].case_key = tasks[1].case_key = "case-1"
        for model, first in (("model-a", 0.9), ("model-b", 0.2)):
            recall, *_ = await _metric_rows(seed, model, "input_tokens")
            seed.add(_copied(recall, "reward:recall", first))
        [extra] = _runnable(
            [
                Task(
                    org=OWNER,
                    name=f"t-{uuid4().hex}",
                    version=1,
                    digest=_digest(f"task-{uuid4()}"),
                    contributor_id=OWNER,
                    title="Extra",
                )
            ]
        )
        seed.add(extra)
        await seed.flush()
        ids = benchmark.benchmark_id, extra.task_id, extra.digest
        await seed.commit()
    await _save_groups(plain, ids[0])
    return ids


async def _land_graders(plain, benchmark_id: UUID) -> None:
    """The review grader's reward lands on its task's trials; the groups save again."""
    async with plain() as session:
        for model, second in (("model-a", 0.8), ("model-b", 0.3)):
            _, review, _ = await _metric_rows(session, model, "input_tokens")
            session.add(_copied(review, "reward:review", second))
        await session.commit()
    await _save_groups(plain, benchmark_id)


async def _stored_judge_row(factory, plain, benchmark_id: UUID) -> None:
    """A real rebuild stores the judge row, and a mark makes the next pass re-pair."""
    await analyze_stats.rebuild_benchmark(factory, benchmark_id)
    judge = await _judge_row(plain, benchmark_id)
    await _check(judge, "setup: the rebuild stored no judge row", plain, benchmark_id)
    assert judge is not None
    async with plain() as session:
        await analyze_parts.mark_boards(session, [judge.board_id])
        await session.commit()


async def _judge_ready(
    api_app, isolated_engine, monkeypatch, stored: bool
) -> tuple[async_sessionmaker, async_sessionmaker, UUID, UUID, str]:
    """A benchmark whose next rebuild pairs its graders, with a judge row already stored
    when *stored*; returns both session factories and the scene's ids."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    benchmark_id, extra_id, digest = await _scene(plain)
    # The boards first, as production builds them, before any grader dimension lands.
    built = await analyze_stats.rebuild_benchmark(factory, benchmark_id)
    await _check(
        not built.failed, "setup: the first rebuild failed", plain, benchmark_id
    )
    await _check(
        await _judge_row(plain, benchmark_id) is None,
        "setup: the first rebuild left a judge row",
        plain,
        benchmark_id,
    )
    await _check(
        await _judged_parts(plain, benchmark_id),
        "setup: the first rebuild left a group board without tasks and cells",
        plain,
        benchmark_id,
    )
    await _land_graders(plain, benchmark_id)
    if stored:
        await _stored_judge_row(factory, plain, benchmark_id)
    await _check(
        (await _judge_row(plain, benchmark_id) is not None) is stored,
        "setup: the judge row is not as the case says",
        plain,
        benchmark_id,
    )
    return factory, plain, benchmark_id, extra_id, digest


@pytest.mark.parametrize("stored", [False, True], ids=["first-row", "row-stored"])
async def test_a_judge_pairing_store_and_a_member_append_finish_without_deadlock(
    client, api_app, isolated_engine, monkeypatch, stored
):
    """The judge store, paused holding the owner lock, crosses an append holding the
    benchmark FOR UPDATE; a stored judge row has no insert to cross."""
    factory, plain, benchmark_id, extra_id, digest = await _judge_ready(
        api_app, isolated_engine, monkeypatch, stored
    )
    reached, release, first = asyncio.Event(), asyncio.Event(), []
    real = analyze_stats._store_judge

    async def paused(*args, **named) -> None:
        """Hold the first judge store after its owner lock, then run the real store."""
        if not reached.is_set():
            first.append((args[2], args[3] is not None))
            reached.set()
            await release.wait()
        await real(*args, **named)

    monkeypatch.setattr(analyze_stats, "_store_judge", paused)

    async def append():
        """The owner's real append of the one task the benchmark does not hold."""
        return await client.post(
            f"/custom-benchmarks/{benchmark_id}/tasks/append",
            headers=as_user(OWNER),
            json={"tasks": [{"task_id": str(extra_id), "digest": digest}]},
        )

    with _deadlocks(isolated_engine) as deadlocks:
        holding = asyncio.create_task(
            analyze_stats.rebuild_benchmark(factory, benchmark_id)
        )
        crossing, arrived = None, asyncio.create_task(reached.wait())
        try:
            await asyncio.wait(
                {arrived, holding}, timeout=60, return_when=asyncio.FIRST_COMPLETED
            )
            await _check(
                reached.is_set(),
                "setup: the rebuild never reached the judge store",
                plain,
                benchmark_id,
            )
            await _check(
                await _judged_parts(plain, benchmark_id),
                "setup: the rebuild left a group board without tasks and cells",
                plain,
                benchmark_id,
            )
            await _check(
                first and first[0][1],
                "setup: the judge step saw no two-grader case",
                plain,
                benchmark_id,
            )
            await _check(
                first == [(stored, True)],
                f"setup: the judge store was called as {first}, not {[(stored, True)]}",
                plain,
                benchmark_id,
            )
            crossing = asyncio.create_task(append())
            async with plain() as observer:
                # Review finding shown invalid: PostgreSQL emits no event when a backend
                # starts a lock wait, so this bounded read of pg_stat_activity is the
                # only signal and is test-only sequencing (Code rule 11), not polling.
                await _waits_on_a_lock(observer, crossing)
            release.set()
            held, appended = await asyncio.wait_for(
                asyncio.gather(holding, crossing, return_exceptions=True), 60
            )
        finally:
            release.set()
            tasks = [task for task in (holding, crossing, arrived) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    assert not deadlocks, deadlocks
    assert not isinstance(appended, BaseException), appended
    assert appended.status_code == 200, appended.text
    assert not isinstance(held, BaseException) and not held.failed, held
    async with plain() as check:
        members = set(
            await check.scalars(
                sa.select(CustomBenchmarkTask.task_id).where(
                    CustomBenchmarkTask.benchmark_id == benchmark_id
                )
            )
        )
        assert extra_id in members
        assert await check.get(AnalyzeJudgeStats, benchmark_id) is not None


async def _delete_benchmark(client, benchmark_id: UUID) -> None:
    """Delete the benchmark through its own two-step route, as its owner."""
    path = f"/custom-benchmarks/{benchmark_id}/delete"
    preview = await client.post(f"{path}/preview", headers=as_user(OWNER))
    assert preview.status_code == 200, preview.text
    done = await client.post(
        path,
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(OWNER),
    )
    assert done.status_code == 200, done.text
    assert done.json()["outcome"] == "deleted", done.text


@pytest.mark.parametrize("stored", [False, True], ids=["first-row", "row-stored"])
async def test_a_benchmark_deleted_before_the_judge_store_locks_is_not_stored_into(
    client, api_app, isolated_engine, monkeypatch, stored
):
    """A delete committed after the judge step read the boards stores nothing and fails
    nothing; only a step that saw no judge mark asks for another pass."""
    factory, plain, benchmark_id, _, _ = await _judge_ready(
        api_app, isolated_engine, monkeypatch, stored
    )
    reached, release = asyncio.Event(), asyncio.Event()
    real = analyze_stats._lock_judge_store

    async def paused(session, benchmark_id: UUID) -> None:
        """Hold the judge step before its key share, then take the real lock."""
        reached.set()
        await release.wait()
        await real(session, benchmark_id)

    monkeypatch.setattr(analyze_stats, "_lock_judge_store", paused)
    holding = asyncio.create_task(
        analyze_stats.rebuild_benchmark(factory, benchmark_id)
    )
    arrived = asyncio.create_task(reached.wait())
    try:
        await asyncio.wait(
            {arrived, holding}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
        await _check(
            reached.is_set(),
            "setup: the rebuild never reached the judge lock",
            plain,
            benchmark_id,
        )
        await asyncio.wait_for(_delete_benchmark(client, benchmark_id), 60)
        release.set()
        rebuilt = await asyncio.wait_for(holding, 60)
    finally:
        release.set()
        for task in (holding, arrived):
            if not task.done():
                task.cancel()
        await asyncio.gather(holding, arrived, return_exceptions=True)
    # No judge row: `computed.fresh` finds no boards and asks again; a stored row's mark
    # went with its delete, so `_moved` stops the step and asks for nothing.
    assert rebuilt == RebuildPass(again=not stored), rebuilt
    async with plain() as check:
        assert await check.get(CustomBenchmark, benchmark_id) is None
        assert await check.get(AnalyzeJudgeStats, benchmark_id) is None
