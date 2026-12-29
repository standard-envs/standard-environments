"""The group Analyze opens when none is named: the first saved one with a ranked row
the viewer reads, on a custom benchmark and on a public dataset."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from custom_benchmarks_unit_support import OWNER, Result, Scalars, Session, benchmark
from fastapi import HTTPException
from selected_reads_support import selected_rows
from sqlalchemy.engine import result_tuple

from ge_api.db.tables import (
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    CustomBenchmark,
    LeaderboardGroup,
    RunGroup,
)
from ge_api.routers import custom_benchmarks, datasets
from ge_api.schemas import (
    DatasetLeaderboardGroup,
    DatasetLeaderboardGroupsRead,
    LeaderboardComparisonGroup,
    LeaderboardGroupsSummary,
)
from ge_api.services import (
    dataset_groups,
    leaderboard_groups,
    leaderboard_workflows,
    stored_leaderboard,
)
from ge_core.ports.identity import Principal, Role

READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)
OPERATOR = Principal(user_id="operator", role=Role.ADMIN)
FIRST, SECOND, THIRD = sorted(uuid4() for _ in range(3))
DATASET, TASK = uuid4(), uuid4()


class StoredSession(Session):
    """Answers each read from *stored* rows by the statement's own filter."""

    def __init__(self, *stored: Any, **queues: Any) -> None:
        """Hold *stored*; *queues* are the base session's."""
        super().__init__(**queues)
        self.stored = stored
        self.read: list[str] = []

    async def execute(self, statement: Any, *_args: object) -> Result:
        """The matching rows, each value under its column's name."""
        columns = statement.column_descriptions
        self.read.append(columns[0]["entity"].__name__)
        row = result_tuple([column["name"] for column in columns])
        return Result([row(found) for found in selected_rows(statement, self.stored)])

    async def scalars(self, statement: Any) -> Scalars:
        """The first value of each matching row."""
        return Scalars(row[0] for row in (await self.execute(statement)).rows)


def _group(group_id: UUID, **fields: Any) -> LeaderboardComparisonGroup:
    """A saved group over one task, named by its id."""
    return LeaderboardComparisonGroup(
        group_id=group_id, name=str(group_id), task_ids=[TASK], **fields
    )


def _saved(bench: CustomBenchmark, *group_ids: UUID) -> list[LeaderboardGroup]:
    """The benchmark's saved groups, stored in the order given."""
    return [
        LeaderboardGroup(
            group_id=group_id,
            custom_benchmark_id=bench.benchmark_id,
            kind="benchmark",
            position=position,
            definition=_group(group_id).model_dump(mode="json"),
        )
        for position, group_id in enumerate(group_ids)
    ]


def _board(
    bench: CustomBenchmark, group_id: UUID, trials: int, *, paged: bool = True
) -> tuple[AnalyzeGroupStats, RunGroup]:
    """A group's default board counting *trials* of one run, and that run; a board not
    *paged* has no stored page, so the summary reads live."""
    run = RunGroup(group_id=uuid4())
    counted = [uuid4() for _ in range(trials)]
    board = AnalyzeGroupStats(
        benchmark_id=bench.benchmark_id,
        group_id=group_id,
        partition_id="",
        is_default=True,
        board_id=uuid4(),
        trial_ids=counted,
        run_group_ids=[run.group_id] if counted else [],
        named_run_group_ids=[],
        task_ids=[uuid4()],
        page_trial_ids=[*counted, uuid4()],
        page_id=uuid4() if paged else None,
        group_summary=_group(group_id).model_dump(mode="json"),
    )
    return board, run


@pytest.fixture
def hidden(monkeypatch: pytest.MonkeyPatch) -> set[UUID]:
    """The trials and runs the viewer may not read, empty until a test adds one. Doubles
    for the trial-set, run and task rules, which are SQL this session cannot judge."""
    refused: set[UUID] = set()

    async def authorize(_session: Any, _principal: Any, ids: Collection[UUID]) -> None:
        """Refuse a set holding one hidden trial, as the real rule does."""
        if refused & set(ids):
            raise HTTPException(404, "Trials unavailable")

    async def readable(
        _session: Any, _principal: Any, sets: Mapping[UUID, Collection[UUID]]
    ) -> set[UUID]:
        """The same rule for several sets at once."""
        return {key for key, ids in sets.items() if not refused & set(ids)}

    def runs(_benchmark: Any, _principal: Any) -> list[Any]:
        """The runs this viewer sees, as the filter `visible_run_scope` returns."""
        return [RunGroup.group_id.not_in(list(refused))]

    monkeypatch.setattr(stored_leaderboard, "authorize_trial_set", authorize)
    monkeypatch.setattr(stored_leaderboard, "readable_trial_sets", readable)
    monkeypatch.setattr(stored_leaderboard, "visible_run_scope", runs)
    monkeypatch.setattr(
        stored_leaderboard, "viewer_sees_every_task", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        leaderboard_workflows, "load_task_workflow_flags", AsyncMock(return_value=[])
    )
    return refused


@pytest.mark.parametrize(
    ("counted", "opens"),
    [
        ((0, 2, 3), SECOND),
        ((1, 2, 3), FIRST),
        ((0, 0, 0), None),
    ],
    ids=["first-empty", "first-ranked", "none-ranked"],
)
async def test_the_stored_summary_names_the_first_group_with_a_ranked_row(
    hidden: set[UUID], counted: tuple[int, int, int], opens: UUID | None
) -> None:
    """A group whose board counts no trial is passed over, in saved order."""
    bench = benchmark()
    ids = [FIRST, SECOND, THIRD]
    boards = [_board(bench, i, n) for i, n in zip(ids, counted, strict=True)]
    session = StoredSession(
        *_saved(bench, *ids), *(row for board in boards for row in board)
    )

    summary = await stored_leaderboard.stored_groups_summary(session, bench, OWNER)

    assert summary is not None
    assert [group.group_id for group in summary.groups] == ids
    assert summary.opens_group_id == opens
    assert session.read.count("AnalyzeGroupStats") == 1


async def test_a_board_held_behind_its_page_is_checked_on_its_own(
    hidden: set[UUID],
) -> None:
    """A held board can still count a trial its newer page dropped; a viewer who reads
    the page but not that trial gets the next group."""
    bench = benchmark()
    boards = [
        _board(bench, FIRST, 0),
        _board(bench, SECOND, 2),
        _board(bench, THIRD, 1),
    ]
    held = boards[1][0]
    held.page_trial_ids = held.trial_ids[:1]
    hidden.add(held.trial_ids[1])
    session = StoredSession(
        *_saved(bench, FIRST, SECOND, THIRD), *(row for pair in boards for row in pair)
    )

    summary = await stored_leaderboard.stored_groups_summary(session, bench, OWNER)

    assert summary is not None
    assert summary.opens_group_id == THIRD


async def _live_summary(
    monkeypatch: pytest.MonkeyPatch,
    viewer: Principal,
    bench: CustomBenchmark,
    boards: list[tuple[AnalyzeGroupStats, RunGroup]],
    *unavailable: UUID,
    stored: Sequence[Any] = (),
) -> dict[str, Any]:
    """The summary route's body for a viewer the stored summary does not answer, over
    *boards* and any other rows *stored*."""
    ids = [board.group_id for board, _ in boards]
    live = LeaderboardGroupsSummary(
        archived=False, groups=[_group(i, unavailable=i in unavailable) for i in ids]
    )
    monkeypatch.setattr(leaderboard_groups, "read_groups", AsyncMock(return_value=live))
    session = StoredSession(
        *_saved(bench, *ids),
        *(row for board in boards for row in board),
        *stored,
        scalar=[bench, bench],
    )
    response = await custom_benchmarks.read_leaderboard_groups_summary(
        bench.benchmark_id, viewer, session
    )
    body: dict[str, Any] = json.loads(response.body)
    return body


@pytest.mark.parametrize("viewer", [OWNER, OPERATOR, READER], ids=lambda p: p.user_id)
async def test_the_live_summary_names_the_same_group_to_who_reads_every_trial(
    monkeypatch: pytest.MonkeyPatch, hidden: set[UUID], viewer: Principal
) -> None:
    """A page not stored yet leaves the answer to the live read, which gives the owner,
    an operator without a share and a reader who sees it all the second group."""
    bench = benchmark()
    boards = [
        _board(bench, FIRST, 0, paged=False),
        _board(bench, SECOND, 2),
        _board(bench, THIRD, 2),
    ]

    body = await _live_summary(monkeypatch, viewer, bench, boards)

    assert body["opens_group_id"] == str(SECOND)


@pytest.mark.parametrize("refusal", ["trial", "run"])
@pytest.mark.parametrize(
    ("third", "opens"), [(3, THIRD), (0, None)], ids=["next-ranked", "no-other"]
)
async def test_a_refused_group_reads_as_an_empty_one(
    monkeypatch: pytest.MonkeyPatch,
    hidden: set[UUID],
    refusal: str,
    third: int,
    opens: UUID | None,
) -> None:
    """A group with one trial or run the viewer may not read answers, byte for byte, as
    if it counted nothing, so the viewer never learns that it has results."""
    bench = benchmark()
    ranked = _board(bench, SECOND, 2)
    others = [_board(bench, FIRST, 0, paged=False), _board(bench, THIRD, third)]
    board, run = ranked
    hidden.add(board.trial_ids[1] if refusal == "trial" else run.group_id)

    refused = await _live_summary(
        monkeypatch, READER, bench, [others[0], ranked, others[1]]
    )
    empty = await _live_summary(
        monkeypatch,
        READER,
        bench,
        [others[0], _board(bench, SECOND, 0), others[1]],
    )

    assert refused == empty
    assert refused["opens_group_id"] == (None if opens is None else str(opens))


@pytest.mark.parametrize(
    ("refused", "opens", "asked"),
    [
        ((), 1, [[1]]),
        ((3, 5), 1, [[1]]),
        ((1, 3, 5), 2, [[1], [2, 3, 4, 5, 6, 7, 8]]),
        ((1, 2, 3, 4, 5, 6, 7), 8, [[1], [2, 3, 4, 5, 6, 7, 8]]),
        ((1, 2, 3, 4, 5, 6, 7, 8), None, [[1], [2, 3, 4, 5, 6, 7, 8]]),
    ],
    ids=["none", "later-only", "mixed", "all-but-last", "all"],
)
async def test_the_first_ranked_group_is_asked_alone_then_the_rest_together(
    refused: tuple[int, ...], opens: int | None, asked: list[list[int]]
) -> None:
    """A viewer who reads the first ranked group costs one check; one refused it costs
    two, however many groups refuse them. An empty group is never asked about."""
    ids = {n: uuid4() for n in range(9)}
    numbers = {group_id: n for n, group_id in ids.items()}
    boards = {i: AnalyzeDatasetStats(trial_ids=[uuid4()]) for i in ids.values()}
    boards[ids[0]].trial_ids = []
    calls: list[list[int]] = []

    async def readable(tried: Mapping[UUID, Any]) -> set[UUID]:
        """Keep which groups were asked about, and refuse the *refused* ones."""
        calls.append([numbers[group_id] for group_id in tried])
        return {group_id for group_id in tried if numbers[group_id] not in refused}

    found = await stored_leaderboard.first_ranked_group(
        [_group(group_id) for group_id in ids.values()], boards, readable
    )

    assert found == (None if opens is None else ids[opens])
    assert calls == asked


async def test_a_partition_the_page_does_not_open_on_is_not_counted(
    monkeypatch: pytest.MonkeyPatch, hidden: set[UUID]
) -> None:
    """Ranked rows in an older version's partition leave the group empty as it opens."""
    bench = benchmark()
    older, run = _board(bench, FIRST, 4)
    older.partition_id, older.is_default = "older", False
    boards = [_board(bench, FIRST, 0, paged=False), _board(bench, SECOND, 2)]

    body = await _live_summary(monkeypatch, READER, bench, boards, stored=[older, run])

    assert body["opens_group_id"] == str(SECOND)


async def test_a_masked_group_is_never_opened(
    monkeypatch: pytest.MonkeyPatch, hidden: set[UUID]
) -> None:
    """A group the viewer gets as unavailable is passed over though its trials read."""
    bench = benchmark()
    boards = [
        _board(bench, FIRST, 0, paged=False),
        _board(bench, SECOND, 2),
        _board(bench, THIRD, 2),
    ]

    body = await _live_summary(monkeypatch, READER, bench, boards, SECOND)

    assert body["opens_group_id"] == str(THIRD)


async def test_a_withdrawn_share_reads_no_board() -> None:
    """Once the share is gone the benchmark is not found, before any board is read."""
    bench = benchmark()
    session = StoredSession(*_board(bench, FIRST, 1), scalar=[None])

    with pytest.raises(HTTPException) as refused:
        await custom_benchmarks.read_leaderboard_groups_summary(
            bench.benchmark_id, READER, session
        )

    assert refused.value.status_code == 404
    assert session.read == []


def _pooled(group_id: UUID, trials: int) -> AnalyzeDatasetStats:
    """A dataset group's board counting *trials* of its pool."""
    return AnalyzeDatasetStats(
        dataset_id=DATASET,
        group_id=group_id,
        partition_id="",
        board_id=uuid4(),
        trial_ids=[uuid4() for _ in range(trials)],
        run_group_ids=[],
    )


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A published dataset listing a public group, then two of the reader's own."""
    kinds: dict[UUID, Literal["public", "custom"]] = {
        FIRST: "public",
        SECOND: "custom",
        THIRD: "custom",
    }
    read = DatasetLeaderboardGroupsRead(
        archived=False,
        groups=[
            DatasetLeaderboardGroup(
                **_group(group_id).model_dump(),
                kind=kind,
                version="1",
                editable=kind == "custom",
            )
            for group_id, kind in kinds.items()
        ],
        version="1",
        tasks=[],
        run_groups=[],
        task_versions=[],
        harness_versions={},
    )
    monkeypatch.setattr(datasets, "publication_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(
        dataset_groups, "read_dataset_groups", AsyncMock(return_value=read)
    )


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize(
    ("counted", "refused", "opens"),
    [
        ((1, 1, 1), None, FIRST),
        ((0, 1, 1), None, SECOND),
        ((0, 1, 1), 1, THIRD),
        ((0, 1, 0), 1, None),
    ],
    ids=["public-first", "own-second", "hidden-trial", "hidden-and-no-other"],
)
async def test_a_dataset_opens_its_first_ranked_group(
    hidden: set[UUID],
    counted: tuple[int, int, int],
    refused: int | None,
    opens: UUID | None,
) -> None:
    """The dataset's list answers as a benchmark's does, and never names a board that
    is not in the reader's list, such as another user's group."""
    ids = [FIRST, SECOND, THIRD]
    boards = [_pooled(i, n) for i, n in zip(ids, counted, strict=True)]
    if refused is not None:
        hidden.add(boards[refused].trial_ids[0])
    session = StoredSession(_pooled(uuid4(), 5), *boards)

    read = await datasets.read_dataset_leaderboard_groups(READER, session, DATASET)

    assert [group.group_id for group in read.groups] == ids
    assert read.opens_group_id == opens


async def test_one_saved_group_reads_no_board() -> None:
    """With nothing to choose the answer is null, before the board that has results."""
    bench, group = benchmark(), _group(FIRST)
    session = StoredSession(*_board(bench, FIRST, 2), _pooled(FIRST, 2))

    named = [
        await stored_leaderboard.benchmark_opening_group(
            session, bench, READER, [group]
        ),
        await stored_leaderboard.dataset_opening_group(
            session, DATASET, READER, [group]
        ),
    ]

    assert (named, session.read) == ([None, None], [])


async def test_a_dataset_save_reads_no_board_for_the_opening_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list a save checks itself against leaves the opening group out."""
    rows = [
        LeaderboardGroup(
            group_id=group_id,
            dataset_id=DATASET,
            kind="custom",
            created_by=READER.user_id,
            position=position,
            definition=_group(group_id).model_dump(mode="json"),
        )
        for position, group_id in enumerate([FIRST, SECOND])
    ]
    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[]))
    monkeypatch.setattr(dataset_groups, "_rows", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        dataset_groups, "observed_harness_choices", AsyncMock(return_value=({}, {}))
    )
    session = StoredSession(_pooled(SECOND, 1))

    read = await dataset_groups.read_dataset_groups(session, DATASET, READER)

    assert [group.group_id for group in read.groups] == [FIRST, SECOND]
    assert read.opens_group_id is None
    assert session.read == []
