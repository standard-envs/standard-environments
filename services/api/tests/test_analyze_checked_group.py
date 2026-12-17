"""A custom group's Analyze read looks up the default only among several partitions."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import AnalyzeJudgeStats, CustomBenchmark
from ge_api.services import analyze_stats
from ge_core.ports.identity import Principal, Role

BENCHMARK_ID = UUID("5253b9ff-890b-4784-934c-c3a4437184ce")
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
    """A lone partition still passes the viewer check, over exactly the judge's share
    when the board itself covers no trial or run."""
    board = _board("p1", covers=False)
    judge = _board("") if judged else None
    session, _ = _session([[board]], judge)
    found = _wire(monkeypatch, AsyncMock(return_value={}), readable=False)

    with pytest.raises(
        analyze_stats.AnalyzeStatsUnavailable, match="^Trials unavailable$"
    ):
        await analyze_stats._checked_group(session, VIEWER, BENCHMARK, GROUP_ID, None)

    found.viewer.assert_awaited_once_with(
        session,
        VIEWER,
        BENCHMARK,
        set(judge.trial_ids) if judge else set(),
        set(judge.run_group_ids) if judge else set(),
    )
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
