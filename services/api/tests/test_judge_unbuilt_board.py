"""A group saved while a rebuild pass is past its group steps: the pass's judge step
reads the saved groups now, so it meets the new group's unbuilt placeholder."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from analyze_board_support import _metric_rows, _scored
from custom_benchmark_rounds_api_support import OWNER
from dataset_groups_support import _definition
from dataset_reads_api_support import CURATOR
from leaderboard_groups_support import comparison_document
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import _dataset, _round
from test_rebuild_holds_no_lock import _users

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CanonicalDatasetTask,
    TrialReward,
)
from ge_api.deps import get_session
from ge_api.services import analyze_parts, analyze_stats
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.trial import RewardStatus

#: A real save of one more group: its id and the response.
Add = Callable[[Any, str], Awaitable[tuple[UUID, Any]]]


@dataclass(frozen=True)
class Owner:
    """One kind of board owner: its graded seed and the tables and pass it uses."""

    seed: Callable[[Any], Awaitable[tuple[UUID, Add]]]
    groups: Any
    column: str
    judge: Any
    rebuild: Callable[[Any, UUID], Coroutine[Any, Any, Any]]
    saved: int


def _graded(trial_id: UUID, dimension: str, value: float) -> TrialReward:
    """One grader's scored dimension on a trial, the row projection reads, so a commit
    that projects the family again keeps its `reward:<dimension>` value."""
    return TrialReward(
        trial_id=trial_id, dimension=dimension, value=value, status=RewardStatus.SCORED
    )


async def _benchmark(session) -> tuple[UUID, Add]:
    """A scored benchmark whose first two tasks share a case, each model's trials graded
    by recall on one and review on the other."""
    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session, rebuild=False)
    tasks[0].case_key = tasks[1].case_key = "case-1"
    for model, (first, second) in (("model-a", (0.9, 0.8)), ("model-b", (0.2, 0.3))):
        recall, review, _ = await _metric_rows(session, model, "input_tokens")
        session.add(_graded(recall.trial_id, "recall", first))
        session.add(_graded(review.trial_id, "review", second))
    await drain_score_queue(session, rebuild=False)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups"

    async def add(client, name: str) -> tuple[UUID, Any]:
        """The owner's save of the groups with one more appended."""
        response = await client.get(path, headers=as_user(OWNER))
        assert response.status_code == 200, response.text
        settings = response.json()
        # The seed's runs are Codex 1.0.0, the one harness version it observes.
        versions = {"codex": ["1.0.0"]}
        added = comparison_document(settings, name=name, harness_versions=versions)
        groups = [*settings["groups"], added]
        body = {"version": settings["version"], "groups": groups}
        return UUID(added["group_id"]), await client.put(
            path, headers=as_user(OWNER), json=body
        )

    return benchmark.benchmark_id, add


async def _published(session) -> tuple[UUID, Add]:
    """A published dataset whose two member tasks share a case, one round graded by
    recall on one and review on the other, stored as projection stores them."""
    dataset, members, _ = await _dataset(session)
    trials = await _round(session, members)
    # As the dataset removal case seeds it: members bound to no app component.
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset)
        .values(app_identities=[])
    )
    for task in members:
        task.case_key = "case-1"
    for (trial_id, _job), key in zip(trials, ("recall", "review"), strict=True):
        session.add(_graded(trial_id, key, 0.7))
    await drain_score_queue(session, rebuild=False)

    async def add(client, name: str) -> tuple[UUID, Any]:
        """An admin's save of one more public group."""
        definition = _definition(members, name=name)
        return UUID(definition["group_id"]), await client.post(
            f"/datasets/{dataset}/leaderboard/groups",
            headers=as_user(CURATOR),
            json={"kind": "public", "group": definition},
        )

    return dataset, add


OWNERS = {
    "benchmark": Owner(
        _benchmark,
        AnalyzeGroupStats,
        "benchmark_id",
        AnalyzeJudgeStats,
        analyze_stats.rebuild_benchmark,
        200,
    ),
    "dataset": Owner(
        _published,
        AnalyzeDatasetStats,
        "dataset_id",
        AnalyzeDatasetJudgeStats,
        analyze_stats.rebuild_dataset,
        201,
    ),
}


@pytest.mark.parametrize("kind", list(OWNERS))
@pytest.mark.parametrize("save", ["control", "added"])
async def test_a_group_saved_before_the_judge_step_does_not_fail_the_pass(
    client, api_app, isolated_engine, monkeypatch, caplog, save, kind
):
    """A pass paused before its judge step meets a save adding a group (or, as the
    control, none); released, its judge pairs the built boards and stores its row."""
    owner = OWNERS[kind]
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with plain() as seed:
        await _users(seed)
        owner_id, add = await owner.seed(seed)
        await seed.commit()
    _, built = await add(client, "Built")
    assert built.status_code == owner.saved, f"setup: {built.text}"

    reached, release = asyncio.Event(), asyncio.Event()
    real = analyze_stats._rebuild_step

    async def paused(sessions, board_owner, step, *args, **named):
        """Hold the pass between its last group step and its judge step."""
        if step == "judge" and not reached.is_set():
            reached.set()
            await release.wait()
        return await real(sessions, board_owner, step, *args, **named)

    monkeypatch.setattr(analyze_stats, "_rebuild_step", paused)
    caplog.set_level(logging.WARNING, logger="ge_api.services.analyze_stats")
    holding = asyncio.create_task(owner.rebuild(factory, owner_id))
    arrived = asyncio.create_task(reached.wait())
    try:
        await asyncio.wait(
            {arrived, holding}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
        assert reached.is_set(), "setup: the pass never reached its judge step"
        if save == "added":
            added, saved = await asyncio.wait_for(add(client, "Added"), 60)
            assert saved.status_code == owner.saved, f"setup: {saved.text}"
            async with plain() as check:
                boards = list(
                    await check.scalars(
                        sa.select(owner.groups.board_id).where(
                            getattr(owner.groups, owner.column) == owner_id,
                            owner.groups.group_id == added,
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
        judge = await check.get(owner.judge, owner_id)
    assert judge is not None, "the pass stored no judge pairing"
    if save == "added":
        assert held.again, "the held pass kept no mark of the save, so none follows"
        paired: list[set[UUID]] = []
        judged = analyze_stats._judged_boards

        async def recording(session, query):
            """Note the boards the pairing read: those it digested judged parts of."""
            rows, read = await judged(session, query)
            # Review finding shown invalid: the stored judge row can't show the added
            # board, whose group covers Built's trials, as `_judge_values` takes each
            # case from the board counting most; so this asserts the pairing read it,
            # and what a read board adds to the pairing is for `_judge_values`'s tests.
            paired.append({board for board, _part in read[1]})
            return rows, read

        monkeypatch.setattr(analyze_stats, "_judged_boards", recording)
        follow = await asyncio.wait_for(owner.rebuild(factory, owner_id), 60)
        assert not follow.failed, failures
        async with plain() as check:
            documents = [await analyze_parts.read_document(check, b) for b in boards]
            marks = await analyze_parts.marks_of(check, boards)
        assert all(documents), f"the marked pass left {boards} unbuilt"
        assert not marks, f"the marked pass left {marks} marked"
        assert paired and set(boards) <= paired[-1], (
            f"the marked pass's judge step paired {paired}, not the added {boards}"
        )
