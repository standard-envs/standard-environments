"""A group saved while a rebuild pass is past its group steps: the pass's judge step
reads the saved groups now, so it meets the new group's unbuilt placeholder."""

import asyncio
import logging
from uuid import UUID

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document, seed_comparison_evidence
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER
from test_rebuild_holds_no_lock import _users

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    Task,
    Trial,
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.deps import get_session
from ge_api.services import analyze_parts, analyze_stats
from ge_api.testing import as_user, drain_score_queue


async def _add(client, benchmark_id: UUID, name: str):
    """The owner's real save of one more group; its id and the response."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
    )
    assert response.status_code == 200, response.text
    settings = response.json()
    added = comparison_document(settings, name=name)
    saved = await client.put(
        f"/custom-benchmarks/{benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": [*settings["groups"], added]},
    )
    return UUID(added["group_id"]), saved


async def _graders(session, benchmark_id: UUID) -> None:
    """Put both tasks on one case, a recall grader on one and a review grader on the
    other, stored as projection stores them, so the judge has a case to pair."""
    trials = list(
        await session.execute(
            sa.select(Trial.trial_id, Task)
            .join(Task, Task.task_id == Trial.task_id)
            .where(Trial.job_id.is_not(None))
        )
    )
    names = sorted({task.name for _, task in trials})
    assert len(names) == 2, f"setup: the seed has tasks {names}, not two"
    for trial_id, task in trials:
        task.case_key = "case-1"
        outcome = await session.get(TrialOutcome, trial_id)
        reward = outcome.score_reward if outcome is not None else None
        assert reward is not None, f"setup: trial {trial_id} has no stored reward"
        key = "reward:recall" if task.name == names[0] else "reward:review"
        session.add(
            TrialMetricValue(
                trial_id=trial_id, metric_key=key, value=reward, complete=True
            )
        )
    await session.flush()


@pytest.mark.parametrize("save", ["control", "added"])
async def test_a_group_saved_before_the_judge_step_does_not_fail_the_pass(
    client, api_app, isolated_engine, monkeypatch, caplog, save
):
    """A pass paused before its judge step meets a save adding a group (or, as the
    control, none); released, its judge pairs the built boards and stores its row."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with plain() as seed:
        await _users(seed)
        benchmark, _, _ = await seed_comparison_evidence(seed)
        await drain_score_queue(seed, rebuild=False)
        await _graders(seed, benchmark.benchmark_id)
        benchmark_id = benchmark.benchmark_id
        await seed.commit()
    _, built = await _add(client, benchmark_id, "Built")
    assert built.status_code == 200, f"setup: {built.text}"

    reached, release = asyncio.Event(), asyncio.Event()
    real = analyze_stats._rebuild_step

    async def paused(sessions, owner, step, *args, **named):
        """Hold the pass between its last group step and its judge step."""
        if step == "judge" and not reached.is_set():
            reached.set()
            await release.wait()
        return await real(sessions, owner, step, *args, **named)

    monkeypatch.setattr(analyze_stats, "_rebuild_step", paused)
    caplog.set_level(logging.WARNING, logger="ge_api.services.analyze_stats")
    holding = asyncio.create_task(
        analyze_stats.rebuild_benchmark(factory, benchmark_id)
    )
    arrived = asyncio.create_task(reached.wait())
    try:
        await asyncio.wait(
            {arrived, holding}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
        assert reached.is_set(), "setup: the pass never reached its judge step"
        if save == "added":
            added, saved = await asyncio.wait_for(
                _add(client, benchmark_id, "Added"), 60
            )
            assert saved.status_code == 200, f"setup: {saved.text}"
            async with plain() as check:
                boards = list(
                    await check.scalars(
                        sa.select(AnalyzeGroupStats.board_id).where(
                            AnalyzeGroupStats.benchmark_id == benchmark_id,
                            AnalyzeGroupStats.group_id == added,
                        )
                    )
                )
                documents = [
                    await analyze_parts.read_document(check, b) for b in boards
                ]
            assert boards and not any(documents), (
                f"setup: the added group's boards {boards} are not unbuilt placeholders"
            )
        release.set()
        held = await asyncio.wait_for(holding, 60)
    finally:
        release.set()
        for task in (holding, arrived):
            if not task.done():
                task.cancel()
        await asyncio.gather(holding, arrived, return_exceptions=True)
    failures = [r.getMessage() for r in caplog.records if "rebuild failed" in r.message]
    assert not held.failed, failures
    assert not failures, failures
    async with plain() as check:
        judge = await check.get(AnalyzeJudgeStats, benchmark_id)
    assert judge is not None, "the pass stored no judge pairing"
