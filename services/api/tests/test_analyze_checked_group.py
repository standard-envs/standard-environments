"""An Analyze board read's partition choice and its read rule: the board opens without
a judge comparison its viewer may not read, and is refused only for itself."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, call
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from selected_reads_support import bound
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    AnalyzeDatasetJudgeStats,
    AnalyzeJudgeStats,
    CustomBenchmark,
)
from ge_api.services import analyze_stats
from ge_core.ports.identity import Principal, Role

BENCHMARK_ID = UUID("5253b9ff-890b-4784-934c-c3a4437184ce")
DATASET_ID = UUID("00000000-0000-0000-0000-000000000020")
GROUP_ID = UUID("00000000-0000-0000-0000-000000000010")
BENCHMARK = cast(CustomBenchmark, SimpleNamespace(benchmark_id=BENCHMARK_ID))
VIEWER = Principal(user_id="viewer-1", role=Role.CONTRIBUTOR)


def _board(partition_id: str, covers: bool = True) -> Any:
    """A stored board row with trials and runs of its own, or none if it covers none."""
    return SimpleNamespace(
        board_id=uuid4(),
        partition_id=partition_id,
        trial_ids=[uuid4(), uuid4()] if covers else [],
        run_group_ids=[uuid4()] if covers else [],
    )


def _session(scalars: list[list[Any]], judge: Any) -> tuple[AsyncSession, AsyncMock]:
    """A session answering the partition reads in order, and its judge-row `get`."""
    get = AsyncMock(return_value=judge)
    session = SimpleNamespace(scalars=AsyncMock(side_effect=scalars), get=get)
    return cast(AsyncSession, session), get


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    read_groups: AsyncMock,
    marked: Sequence[Any] = (),
    readable: bool = True,
) -> SimpleNamespace:
    """Patch the selector's collaborators; the doubles a test inspects come back."""
    owner = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    doubles = SimpleNamespace(
        read_groups=read_groups,
        viewer=AsyncMock(return_value=readable),
        families=AsyncMock(return_value={("org", "task")}),
    )
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner)
    monkeypatch.setattr(
        analyze_stats, "saved_groups", lambda _: [SimpleNamespace(group_id=GROUP_ID)]
    )
    monkeypatch.setattr(
        analyze_stats,
        "marks_of",
        AsyncMock(return_value={b.board_id: ("digest", "data") for b in marked}),
    )
    monkeypatch.setattr(analyze_stats, "read_groups", read_groups)
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", doubles.viewer)
    monkeypatch.setattr(analyze_stats, "_saved_families", doubles.families)
    return doubles


@pytest.mark.parametrize("judged", [True, False], ids=["judge", "no-judge"])
@pytest.mark.parametrize(
    ("partition_id", "built", "pending"),
    [(None, True, False), ("p1", True, False), ("gone", False, True)],
    ids=["unnamed-built", "named-built", "named-miss-marked"],
)
async def test_one_partition_is_selected_without_the_default_lookup(
    monkeypatch: pytest.MonkeyPatch,
    partition_id: str | None,
    built: bool,
    pending: bool,
    judged: bool,
) -> None:
    """A lone built or marked partition is the pick, so no board-wide part is read."""
    board = _board("p1")
    judge = _board("") if judged else None
    session, get = _session([[board]] if built else [[], [board]], judge)
    found = _wire(
        monkeypatch,
        AsyncMock(return_value={board.board_id: {"default": False}}),
        marked=[board],
    )

    stored, paired, _, waits = await analyze_stats._checked_group(
        session, VIEWER, BENCHMARK, GROUP_ID, partition_id
    )

    assert (stored, paired, waits) == (board, judge, pending)
    found.read_groups.assert_not_awaited()
    get.assert_awaited_once_with(AnalyzeJudgeStats, BENCHMARK_ID)
    found.viewer.assert_awaited_once_with(
        session,
        VIEWER,
        BENCHMARK,
        {*board.trial_ids, *(judge.trial_ids if judge else ())},
        {*board.run_group_ids, *(judge.run_group_ids if judge else ())},
    )
    found.families.assert_awaited_once_with(session, BENCHMARK, {GROUP_ID})


@pytest.mark.parametrize("judged", [True, False], ids=["judge", "no-judge"])
async def test_one_refused_partition_stops_before_its_families(
    monkeypatch: pytest.MonkeyPatch, judged: bool
) -> None:
    """A refused board is refused as itself too: with a judge it is asked first with
    the judge's share, then alone, and without one it is asked once."""
    board = _board("p1", covers=False)
    judge = _board("") if judged else None
    session, _ = _session([[board]], judge)
    found = _wire(monkeypatch, AsyncMock(return_value={}), readable=False)

    with pytest.raises(
        analyze_stats.AnalyzeStatsUnavailable, match="^Trials unavailable$"
    ):
        await analyze_stats._checked_group(session, VIEWER, BENCHMARK, GROUP_ID, None)

    alone = call(session, VIEWER, BENCHMARK, set(), set())
    paired = (
        [call(session, VIEWER, BENCHMARK, {*judge.trial_ids}, {*judge.run_group_ids})]
        if judge
        else []
    )
    assert found.viewer.await_args_list == [*paired, alone]
    found.families.assert_not_awaited()
    found.read_groups.assert_not_awaited()


@pytest.mark.parametrize(
    ("partition_id", "built", "default", "pending"),
    [("gone", False, 1, True), (None, True, None, False)],
    ids=["named-miss-second-default", "unnamed-built-no-default"],
)
async def test_several_partitions_take_the_group_default(
    monkeypatch: pytest.MonkeyPatch,
    partition_id: str | None,
    built: bool,
    default: int | None,
    pending: bool,
) -> None:
    """Several candidates read every board-wide part and take the default, else the
    first row; the viewer check covers only the one selected."""
    rows = [_board("p1"), _board("p2")]
    judge = _board("")
    session, _ = _session([rows] if built else [[], rows], judge)
    entries = {b.board_id: {"default": i == default} for i, b in enumerate(rows)}
    found = _wire(monkeypatch, AsyncMock(return_value=entries), marked=rows)
    expected = rows[default or 0]

    stored, paired, _, waits = await analyze_stats._checked_group(
        session, VIEWER, BENCHMARK, GROUP_ID, partition_id
    )

    assert (stored, paired, waits) == (expected, judge, pending)
    found.read_groups.assert_awaited_once_with(session, [b.board_id for b in rows])
    found.viewer.assert_awaited_once_with(
        session,
        VIEWER,
        BENCHMARK,
        {*expected.trial_ids, *judge.trial_ids},
        {*expected.run_group_ids, *judge.run_group_ids},
    )


async def test_several_partitions_propagate_a_failed_default_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default lookup several candidates need still fails the read when it fails."""
    rows = [_board("p1"), _board("p2")]
    session, get = _session([rows], _board(""))
    failure = RuntimeError("board-wide part read failed")
    found = _wire(monkeypatch, AsyncMock(side_effect=failure))

    with pytest.raises(RuntimeError) as raised:
        await analyze_stats._checked_group(session, VIEWER, BENCHMARK, GROUP_ID, None)

    assert raised.value is failure
    get.assert_not_awaited()
    found.viewer.assert_not_awaited()


@pytest.mark.parametrize("hidden", ["trial", "run"])
async def test_a_board_opens_without_a_judge_covering_what_its_viewer_cannot_read(
    monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """A judge trial or run the viewer may not read costs them the judge alone."""
    board, judge = _board("p1"), _board("")
    refused = judge.trial_ids[0] if hidden == "trial" else judge.run_group_ids[0]
    session, _ = _session([[board]], judge)
    found = _wire(monkeypatch, AsyncMock(return_value={}))

    async def viewer(_session, _principal, _benchmark, trials, runs):
        """Refuse any set holding the hidden id, as the stored rule does."""
        return refused not in {*trials, *runs}

    found.viewer.side_effect = viewer

    stored, paired, _, waits = await analyze_stats._checked_group(
        session, VIEWER, BENCHMARK, GROUP_ID, None
    )

    assert (stored, paired, waits) == (board, None, False)
    assert found.viewer.await_count == 2
    found.families.assert_awaited_once_with(session, BENCHMARK, {GROUP_ID})


def _wire_dataset(
    monkeypatch: pytest.MonkeyPatch, board: Any, hidden: set[UUID]
) -> None:
    """Patch the dataset read's collaborators and hide *hidden* trials from the viewer,
    through both forms of the trial-set rule."""

    async def readable(_session, _principal, trials):
        """The rule as a bool."""
        return hidden.isdisjoint(trials)

    async def authorize(_session, _principal, trials):
        """The rule as the read's refusal."""
        if not hidden.isdisjoint(trials):
            raise HTTPException(404, "Trials unavailable")

    monkeypatch.setattr(analyze_stats, "readable_group", AsyncMock())
    monkeypatch.setattr(
        analyze_stats, "_partition_rows", AsyncMock(return_value=([board], False))
    )
    monkeypatch.setattr(analyze_stats, "_compared_families", lambda _: set())
    monkeypatch.setattr(analyze_stats, "trial_set_readable", readable)
    monkeypatch.setattr(analyze_stats, "authorize_trial_set", authorize)


@pytest.mark.parametrize("case", ["readable judge", "hidden judge", "no judge"])
async def test_a_dataset_board_opens_with_only_a_judge_its_viewer_can_read(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A public dataset's board follows the custom group's rule for its judge."""
    board = _board("p1")
    judge = None if case == "no judge" else _board("")
    hidden = {judge.trial_ids[0]} if judge and case == "hidden judge" else set()
    session, get = _session([], judge)
    _wire_dataset(monkeypatch, board, hidden)

    stored, paired, _, waits = await analyze_stats._checked_dataset(
        session, VIEWER, DATASET_ID, GROUP_ID, None
    )

    expected = judge if case == "readable judge" else None
    assert (stored, paired, waits) == (board, expected, False)
    get.assert_awaited_once_with(AnalyzeDatasetJudgeStats, DATASET_ID)


@pytest.mark.parametrize("judged", [True, False], ids=["judge", "no-judge"])
async def test_a_dataset_board_its_viewer_cannot_read_stays_refused(
    monkeypatch: pytest.MonkeyPatch, judged: bool
) -> None:
    """A hidden trial of the board itself is the same 404 with or without a judge."""
    board = _board("p1")
    session, _ = _session([], _board("") if judged else None)
    _wire_dataset(monkeypatch, board, {board.trial_ids[0]})

    with pytest.raises(HTTPException) as refused:
        await analyze_stats._checked_dataset(
            session, VIEWER, DATASET_ID, GROUP_ID, None
        )

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Trials unavailable",
    )


async def test_a_left_out_judge_shows_nowhere_in_the_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status a viewer gets without the judge names no judge, asks about none of its
    trials or tasks, and shows no mark it holds."""
    board, judge = _board("p1"), _board("")
    board.computed_at = datetime(2026, 12, 22, tzinfo=UTC)
    session, _ = _session([[board], []], judge)
    found = _wire(monkeypatch, AsyncMock(return_value={}))
    found.viewer.side_effect = [False, True]
    checked = await analyze_stats._checked_group(
        session, VIEWER, BENCHMARK, GROUP_ID, None
    )

    async def marks(_session, boards):
        """Only the judge is waiting for a rebuild."""
        return {b: ("digest", "data") for b in boards if b == judge.board_id}

    monkeypatch.setattr(analyze_stats, "marks_of", marks)
    monkeypatch.setattr(
        analyze_stats, "built_boards", AsyncMock(return_value={board.board_id})
    )
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, False))
    )
    for name in ("board_judging", "board_invented_claims"):
        monkeypatch.setattr(analyze_stats, name, AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "visible_grades", AsyncMock(return_value=[]))

    status = await analyze_stats._status(session, VIEWER, *checked)

    assert status["judge_board_id"] is None
    assert status["scores_updating"] is False
    asked = cast(AsyncMock, session.scalars).await_args_list[-1].args[0]
    values = bound(asked)
    assert board.trial_ids in values
    assert not any(str(trial) in str(values) for trial in judge.trial_ids)
