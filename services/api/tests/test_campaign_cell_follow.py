"""Mocked campaign follow decisions; no database or lock execution."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result
from selected_reads_support import Reads, asked, bound

from ge_api.db.tables import Campaign
from ge_api.services import campaign_cells, campaigns
from ge_api.services.campaign_source import CampaignSource
from ge_api.services.evaluation_config import judge_identity


async def test_ordinary_follow_requests_existing_tile_locks() -> None:
    """Without outside candidates the follow locks its exact ordinary tiles."""
    campaign_id, task_id = uuid4(), uuid4()
    session = Reads({("task_id",): [[(task_id,)]]})
    execute = AsyncMock(wraps=session.execute)
    session.execute = execute

    moved, remaining = await campaign_cells._lock_follow_tiles(
        session, {(campaign_id, task_id)}, {}
    )

    assert (moved, remaining) == (set(), set())
    execute.assert_awaited_once()
    (query,) = execute.await_args.args
    assert query._for_update_arg is not None
    assert tuple(column.key for column in query._order_by_clauses) == (
        "campaign_id",
        "ordinal",
    )
    assert bound(query) == [[campaign_id], [task_id]]


class Position(NamedTuple):
    """Existing or absent tile position returned by the ordered read."""

    campaign_id: UUID
    task_id: UUID
    ordinal: int
    absent: bool


class LockedTile(NamedTuple):
    """The current task at a locked campaign ordinal."""

    task_id: UUID
    campaign_id: UUID
    ordinal: int


def prepared_tile(campaign_id: UUID, task_id: UUID, ordinal: int) -> dict[str, Any]:
    """A finished carry, in the shape the Library preparation writes."""
    return {
        "campaign_id": campaign_id,
        "task_id": task_id,
        "ordinal": ordinal,
        "task_name": f"task-{ordinal}",
        "state": "finished",
        "contributor_user_id": "owner-1",
        "contributor_ref": "ref",
        "contributor_label": "Owner",
        "trial_id": uuid4(),
        "job_id": uuid4(),
        "reward": 1.0,
        "finished_at": datetime(2026, 12, 8, tzinfo=UTC),
    }


def record(
    trace: Mock, name: str, monkeypatch: pytest.MonkeyPatch, owner: Any, op: Any
) -> None:
    """Attach an awaited boundary to the common call trace."""
    trace.attach_mock(op, name)
    monkeypatch.setattr(owner, name, op)


def query_pairs(statement: Any) -> set[tuple[UUID, UUID]]:
    """Return the first two array binds as exact pairs, not a cross product."""
    left, right, *_ = bound(statement)
    return set(zip(left, right, strict=True))


async def test_mixed_follow_interleaves_locks_and_inserts_in_position_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An insert conflict and a moved Community ordinal remain eligible for follow."""
    library, community = UUID(int=1), UUID(int=2)
    regular, inserted, conflict, unprepared, existing, old, current = (
        uuid4() for _ in range(7)
    )
    positions = [
        Position(library, regular, 0, False),
        Position(library, inserted, 1, True),
        Position(library, conflict, 2, True),
        Position(library, unprepared, 3, True),
        Position(library, existing, 4, False),
        Position(community, old, 0, False),
    ]
    prepared = {
        (library, inserted): prepared_tile(library, inserted, 1),
        (library, conflict): prepared_tile(library, conflict, 2),
    }
    outside = {
        (library, task): None for task in (inserted, conflict, unprepared, existing)
    }
    outside[community, old] = 0
    ordinary = {(library, regular)}
    library_keys = {
        (library, task) for task in (inserted, conflict, unprepared, existing)
    }
    session = Reads(
        {
            ("campaign_id", "task_id", "ordinal", "absent"): [positions],
            ("task_id",): [[(regular,)]],
            ("insert", "CampaignTask"): [[(library, inserted)]],
            ("task_id", "campaign_id", "ordinal"): [
                [LockedTile(existing, library, 4), LockedTile(current, community, 0)]
            ],
        }
    )
    trace = Mock()
    record(trace, "execute", monkeypatch, session, AsyncMock(wraps=session.execute))
    record(
        trace,
        "prepare_library_follow_tiles",
        monkeypatch,
        campaigns,
        AsyncMock(return_value=prepared),
    )

    moved, remaining = await campaign_cells._lock_follow_tiles(
        session, ordinary, outside
    )

    assert moved == {library}
    assert remaining == {(library, conflict), (library, existing), (community, current)}
    assert [entry[0] for entry in trace.mock_calls] == [
        "execute",
        "prepare_library_follow_tiles",
        "execute",
        "execute",
        "execute",
    ]
    trace.prepare_library_follow_tiles.assert_awaited_once_with(session, library_keys)
    positions_read, first_lock, insert, last_lock = [
        args.args[0] for args in trace.execute.await_args_list
    ]
    assert tuple(col.key for col in positions_read._order_by_clauses) == (
        "campaign_id",
        "ordinal",
    )
    assert query_pairs(positions_read) == ordinary | library_keys
    _, _, position_campaigns, position_ordinals, absent_campaigns, absent_tasks = bound(
        positions_read
    )
    assert list(zip(position_campaigns, position_ordinals, strict=True)) == [
        (community, 0)
    ]
    assert set(zip(absent_campaigns, absent_tasks, strict=True)) == library_keys
    assert query_pairs(first_lock) == ordinary
    assert first_lock._for_update_arg is not None
    assert insert.is_insert
    assert tuple(col.key for col in insert.select._order_by_clauses) == (
        "campaign_id",
        "ordinal",
    )
    assert inserted in bound(insert) and conflict in bound(insert)
    assert unprepared not in bound(insert)
    assert query_pairs(last_lock) == {(library, existing)}
    _, _, campaigns_bound, ordinals_bound = bound(last_lock)
    assert list(zip(campaigns_bound, ordinals_bound, strict=True)) == [(community, 0)]
    assert last_lock._for_update_arg is not None


async def test_existing_library_tile_needs_no_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already materialized Library tile is locked and returned for adoption."""
    key = (uuid4(), uuid4())
    session = Reads(
        {
            ("campaign_id", "task_id", "ordinal", "absent"): [
                [Position(*key, 1, False)]
            ],
            ("task_id",): [[(key[1],)]],
        }
    )
    prepare = AsyncMock()
    monkeypatch.setattr(campaigns, "prepare_library_follow_tiles", prepare)

    assert await campaign_cells._lock_follow_tiles(session, set(), {key: None}) == (
        set(),
        {key},
    )

    prepare.assert_not_awaited()
    (query,) = session.asked[("task_id",)]
    assert query._for_update_arg is not None
    assert query_pairs(query) == {key}


def campaign_stub(*, library: bool, attempts: int = 1) -> Any:
    """A campaign entity with the source and locked setup the score picker reads."""
    here = Mock(spec=Campaign)
    here.campaign_id = uuid4()
    here.dataset_id = uuid4() if library else None
    here.custom_benchmark_id = None if library else uuid4()
    here.harness = "codex"
    here.harness_version = "0.156.0"
    here.provider = "openai"
    here.model = "gpt-5.5"
    here.setup = {
        "harness": "codex",
        "harness_version": "0.156.0",
        "provider": "openai",
        "model": "gpt-5.5",
        "reasoning_effort": None,
        "options": {},
        "judge": {},
        "n_attempts": attempts,
        "lane": "gcp-batch",
    }
    return here


class ScoreRow(NamedTuple):
    """The ten columns the outside-score picker consumes."""

    campaign: Any
    tile_id: UUID
    trial_id: UUID | None
    scored_version: int | None
    scored_at: datetime | None
    scored_model: str | None
    scored_options: dict[str, Any] | None
    scored_judge: Any
    source_org: str | None
    source_name: str | None


class CandidateRow(NamedTuple):
    """The twelve columns of the combined candidate query."""

    campaign: Any
    tile_id: UUID | None
    trial_id: UUID | None
    scored_version: int | None
    scored_at: datetime | None
    scored_model: str | None
    scored_options: dict[str, Any] | None
    scored_judge: Any
    source_org: str | None
    source_name: str | None
    kind: str | None
    tile_ordinal: int | None


def score(here: Any, task: UUID, trial: UUID) -> ScoreRow:
    """A finished single-attempt grade fitting the stored setup."""
    return ScoreRow(
        here,
        task,
        trial,
        1,
        datetime(2026, 12, 8, tzinfo=UTC),
        "gpt-5.5",
        {},
        judge_identity({}),
        "acme",
        "alpha",
    )


def candidate(here: Any, task: UUID | None, kind: str) -> CandidateRow:
    """A non-score arm of the union with null score details."""
    return CandidateRow(
        here, task, None, None, None, None, None, None, None, None, kind, None
    )


CANDIDATE_COLUMNS = (
    "Campaign",
    "tile_id",
    "trial_id",
    "scored_version",
    "scored_at",
    "scored_model",
    "scored_options",
    "scored_judge",
    "source_org",
    "source_name",
    "kind",
    "tile_ordinal",
)


PROBE = ("has_any_campaign", "has_live_campaign")
REDUCED = ("campaign_id", "tile_id", "kind")


async def test_empty_campaign_probe_skips_tile_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty campaign table skips tile reads and outside score construction."""
    session = Reads({PROBE: [[(False, False)]]})
    tiles = Mock(wraps=campaigns._event_score_tiles)
    monkeypatch.setattr(campaigns, "_event_score_tiles", tiles)
    result = await campaign_cells.read_follow_candidates(session, [uuid4()])
    assert result == campaigns.FollowScoreCandidates(set(), {}, set(), set())
    tiles.assert_not_called()
    assert list(session.asked) == [PROBE]
    assert ["filling", "open"] in bound(session.asked[PROBE][0])


async def test_inactive_campaigns_keep_carries_and_comparisons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ended tiles and unpublished setups still follow without an outside score read."""
    ended, pending = campaign_stub(library=False), campaign_stub(library=True)
    task = uuid4()
    session = Reads(
        {
            PROBE: [[(True, False)]],
            REDUCED: [
                [
                    (ended.campaign_id, task, "ordinary"),
                    (pending.campaign_id, task, "setup"),
                    (ended.campaign_id, None, "comparison"),
                ]
            ],
        }
    )
    tiles = Mock(wraps=campaigns._event_score_tiles)
    monkeypatch.setattr(campaigns, "_event_score_tiles", tiles)
    result = await campaign_cells.read_follow_candidates(
        session, [], [("acme", "alpha")], withdrawing=True
    )
    assert result == campaigns.FollowScoreCandidates(
        {(ended.campaign_id, task)}, {}, {pending.campaign_id}, {ended.campaign_id}
    )
    tiles.assert_not_called()
    (reduced,) = session.asked[REDUCED]
    assert ["filling", "open"] in bound(reduced)
    assert "live" in bound(reduced)


@pytest.mark.parametrize("ordinary", [False, True])
async def test_a_new_live_campaign_replaces_reduced_candidates(ordinary: bool) -> None:
    """A new live row triggers full discovery even without any ordinary matches."""
    here = campaign_stub(library=False)
    stale, task = uuid4(), uuid4()
    rows: list[tuple[UUID, UUID | None, str]] = (
        [(here.campaign_id, stale, "ordinary")] if ordinary else []
    )
    rows.append((here.campaign_id, None, "live"))
    session = Reads(
        {
            PROBE: [[(True, False)]],
            REDUCED: [rows],
            CANDIDATE_COLUMNS: [
                [CandidateRow(*score(here, task, uuid4()), "outside", 7)]
            ],
        }
    )
    result = await campaign_cells.read_follow_candidates(session, [uuid4()])
    assert result == campaigns.FollowScoreCandidates(
        set(), {(here.campaign_id, task): 7}, set(), set()
    )
    assert [len(session.asked[key]) for key in (PROBE, REDUCED, CANDIDATE_COLUMNS)] == [
        1,
        1,
        1,
    ]


async def test_read_follow_candidates_classifies_matching_scores_and_targets() -> None:
    """One snapshot yields ordinary, Library, Community, setup and comparison keys."""
    here = campaign_stub(library=True)
    community = campaign_stub(library=False)
    repeated = campaign_stub(library=False, attempts=2)
    regular, library_task, community_task, refused_task, setup_task = (
        uuid4() for _ in range(5)
    )
    job_id = uuid4()
    session = Reads(
        {
            PROBE: [[(True, True)]],
            CANDIDATE_COLUMNS: [
                [
                    candidate(here, regular, "ordinary"),
                    candidate(community, setup_task, "setup"),
                    candidate(repeated, None, "comparison"),
                    CandidateRow(*score(here, library_task, uuid4()), "outside", None),
                    CandidateRow(
                        *score(community, community_task, uuid4()), "outside", 7
                    ),
                    CandidateRow(*score(repeated, refused_task, uuid4()), "outside", 2),
                ]
            ],
        }
    )

    result = await campaign_cells.read_follow_candidates(
        session, [job_id], [("z", "beta"), ("acme", "alpha")], withdrawing=True
    )

    assert result == campaigns.FollowScoreCandidates(
        {(here.campaign_id, regular)},
        {
            (here.campaign_id, library_task): None,
            (community.campaign_id, community_task): 7,
        },
        {community.campaign_id},
        {repeated.campaign_id},
    )
    (query,) = session.asked[CANDIDATE_COLUMNS]
    params = bound(query)
    assert [job_id] in params
    assert ["acme", "z"] in params and ["alpha", "beta"] in params


@pytest.mark.parametrize("unfenced", [True, False])
async def test_unfenced_flag_is_read_even_without_candidate_rows(
    unfenced: bool,
) -> None:
    """An outer-join witness rejects a returned fork even if no tile was found."""
    session = SimpleNamespace()

    async def execute(statement: Any) -> Result:
        """Answer only the candidate read carrying the fence witness."""
        assert asked(statement)[0] == (*CANDIDATE_COLUMNS, "unfenced_return")
        params = statement.compile().params
        return Result(
            [
                SimpleNamespace(
                    **dict.fromkeys(CandidateRow._fields),
                    unfenced_return=params["fork_fence_probe"],
                )
            ]
        )

    session.execute = execute
    if unfenced:
        with pytest.raises(RuntimeError, match="a fork returned"):
            await campaign_cells.read_follow_candidates(
                session, [], unfenced_return=sa.bindparam("fork_fence_probe", unfenced)
            )
    else:
        result = await campaign_cells.read_follow_candidates(
            session, [], unfenced_return=sa.bindparam("fork_fence_probe", unfenced)
        )
        assert result == campaigns.FollowScoreCandidates(set(), {}, set(), set())


async def test_prepare_library_follow_only_carries_selected_matching_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preparation sends matching winners and their locked setup to the carry reader."""
    here = campaign_stub(library=True)
    repeated = campaign_stub(library=True, attempts=2)
    task, trial, refused = uuid4(), uuid4(), uuid4()
    row = prepared_tile(here.campaign_id, task, 3)
    row["trial_id"] = trial
    session = Reads(
        {
            (None, *CANDIDATE_COLUMNS[1:10]): [
                [score(here, task, trial), score(repeated, refused, uuid4())]
            ]
        }
    )
    fenced = Mock(return_value=True)
    carry = AsyncMock(return_value={task: row})
    monkeypatch.setattr(campaigns, "library_score_is_fenced", fenced)
    monkeypatch.setattr(campaigns, "_carry_rows", carry)

    result = await campaigns.prepare_library_follow_tiles(
        session, {(here.campaign_id, task), (repeated.campaign_id, refused)}
    )

    assert result == {(here.campaign_id, task): row}
    (query,) = session.asked[(None, *CANDIDATE_COLUMNS[1:10])]
    arrays = [
        value
        for value in bound(query)
        if isinstance(value, list) and all(isinstance(item, UUID) for item in value)
    ]
    assert set(zip(*arrays, strict=True)) == {
        (here.campaign_id, task),
        (repeated.campaign_id, refused),
    }
    fenced.assert_called_once_with(session, ("acme", "alpha"), here.dataset_id)
    carry.assert_awaited_once_with(
        session,
        here.campaign_id,
        CampaignSource(dataset_id=here.dataset_id),
        [(task, trial)],
        "codex",
        "0.156.0",
        {},
        {},
    )


async def test_adopt_follow_passes_exact_pairs_and_refused_grades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adoption re-reads only remaining pairs and keeps the rejected grades."""
    pair = (uuid4(), uuid4())
    trial = uuid4()
    refused_row = lost(cell(state="finished", regraded=True))._replace(
        campaign_id=pair[0], task_id=pair[1], graded_trial=trial
    )
    refused = {(*pair, trial): refused_row}
    # Use a distinct returned campaign so copying the input does not pass.
    moved = uuid4()
    session = Reads({})
    adopt = AsyncMock(return_value={moved})
    monkeypatch.setattr(campaigns, "_adopt_open_tasks", adopt)

    assert await campaigns.adopt_follow_tiles(
        session, [pair], refused_grades=refused
    ) == {moved}

    adopt.assert_awaited_once()
    args, kwargs = adopt.await_args
    assert args[0] is session
    assert query_pairs(args[1]) == {pair}
    assert kwargs == {"follow": True, "refused_grades": refused}


@pytest.mark.parametrize("withdrawing", [False, True])
@pytest.mark.parametrize("with_extra", [False, True])
async def test_follow_without_tiles_preserves_setup_publication_targets(
    monkeypatch: pytest.MonkeyPatch, withdrawing: bool, with_extra: bool
) -> None:
    """Setup-only campaigns return for publication; extra locks include withdrawals."""
    setup, extra, job = uuid4(), uuid4(), uuid4()
    extras = [extra] if with_extra else []
    families = [("acme", "alpha")]
    fence = sa.bindparam("fenced", False)
    session = Reads({})
    trace = Mock()
    record(
        trace,
        "read_follow_candidates",
        monkeypatch,
        campaign_cells,
        AsyncMock(
            return_value=campaigns.FollowScoreCandidates(set(), {}, {setup}, set())
        ),
    )
    record(trace, "lock_campaigns", monkeypatch, campaign_cells, AsyncMock())
    record(trace, "hold_campaigns", monkeypatch, campaign_cells, AsyncMock())
    record(trace, "_lock_follow_tiles", monkeypatch, campaign_cells, AsyncMock())

    result = await campaign_cells.follow_jobs(
        session,
        [job],
        extras,
        families,
        withdrawing=withdrawing,
        unfenced_return=fence,
    )

    assert result == {setup}
    trace.read_follow_candidates.assert_awaited_once_with(
        session, [job], families, withdrawing=withdrawing, unfenced_return=fence
    )
    expected = ["read_follow_candidates"]
    if with_extra:
        expected += ["lock_campaigns"]
        trace.lock_campaigns.assert_awaited_once_with(
            session,
            {setup, extra} if withdrawing else {extra},
            ending=True,
        )
    assert [entry[0] for entry in trace.mock_calls] == expected
    assert not session.asked


@pytest.mark.parametrize("with_extra", [False, True])
@pytest.mark.parametrize("needs_adoption", [False, True])
async def test_outside_only_follow_holds_campaigns_before_tiles(
    monkeypatch: pytest.MonkeyPatch, with_extra: bool, needs_adoption: bool
) -> None:
    """Inserted tiles need no adoption; remaining keys follow after the hold."""
    inserted, outside, setup, extra = (uuid4() for _ in range(4))
    key = (outside, uuid4())
    current = (outside, uuid4())
    candidates = campaigns.FollowScoreCandidates(
        set(), {key: 3, (inserted, uuid4()): None}, {setup}, set()
    )
    session = Reads({})
    trace = Mock()
    record(trace, "lock_campaigns", monkeypatch, campaign_cells, AsyncMock())
    record(trace, "hold_campaigns", monkeypatch, campaign_cells, AsyncMock())
    record(
        trace,
        "_lock_follow_tiles",
        monkeypatch,
        campaign_cells,
        AsyncMock(return_value=({inserted}, {current} if needs_adoption else set())),
    )
    record(
        trace,
        "adopt_follow_tiles",
        monkeypatch,
        campaigns,
        AsyncMock(return_value={outside}),
    )
    read = AsyncMock()
    monkeypatch.setattr(campaign_cells, "read_follow_candidates", read)

    result = await campaign_cells.follow_jobs(
        session,
        [uuid4()],
        [extra] if with_extra else [],
        withdrawing=True,
        candidates=candidates,
    )

    expected = {inserted, setup}
    if needs_adoption:
        expected.add(outside)
    assert result == expected
    read.assert_not_awaited()
    lock_call = (
        call.lock_campaigns(session, {inserted, outside, setup, extra}, ending=True)
        if with_extra
        else call.hold_campaigns(session, {inserted, outside, setup}, any_status=True)
    )
    assert trace.mock_calls == [
        lock_call,
        call._lock_follow_tiles(session, set(), candidates.outside),
        *([call.adopt_follow_tiles(session, {current})] if needs_adoption else []),
    ]
    assert not session.asked


class FollowCell(NamedTuple):
    """The full cell and grade columns read after tile locks."""

    campaign_id: UUID
    task_id: UUID
    group_id: UUID | None
    state: str
    job_id: UUID | None
    trial_id: UUID | None
    reward: float | None
    finished_at: datetime | None
    last_failure: str | None
    n_attempts: int | None
    return_count: int
    campaign_status: str
    graded_trial: UUID | None
    graded_job: UUID | None
    graded_eligible: bool | None
    graded_reward: float | None
    graded_at: datetime | None
    graded_digest: str | None
    held_digest: str | None
    graded_readable: bool
    graded_lineage: bool
    graded_judge: Any
    locked_judge: Any


class LostGrade(NamedTuple):
    """The lost-carry query's grade and identity columns."""

    campaign_id: UUID
    task_id: UUID
    graded_trial: UUID | None
    graded_job: UUID | None
    graded_eligible: bool | None
    graded_reward: float | None
    graded_at: datetime | None
    graded_digest: str | None
    held_digest: str | None
    graded_readable: bool
    graded_lineage: bool
    graded_judge: Any
    locked_judge: Any


def cell(
    *,
    state: str,
    group: UUID | None = None,
    regraded: bool = False,
    returns: int = 0,
    status: str = "open",
) -> FollowCell:
    """A realistic locked row, using null grades on rows without a regrade."""
    finished = state == "finished"
    stamp = datetime(2026, 12, 8, tzinfo=UTC) if finished else None
    return FollowCell(
        uuid4(),
        uuid4(),
        group,
        state,
        uuid4() if group or finished else None,
        uuid4() if finished else None,
        1.0 if finished else None,
        stamp,
        None,
        1 if group else None,
        returns,
        status,
        uuid4() if regraded else None,
        uuid4() if regraded else None,
        False if regraded else None,
        None,
        stamp if regraded else None,
        "same" if regraded else None,
        "same" if finished else None,
        regraded,
        regraded,
        judge_identity({}) if regraded else None,
        {},
    )


def lost(row: FollowCell) -> LostGrade:
    """The lost query can return an already-seen grade or an ungraded lost carry."""
    return LostGrade(row.campaign_id, row.task_id, *row[12:])


def key_of(row: FollowCell) -> tuple[UUID, UUID]:
    """Return the tile's two stored identity columns."""
    return row.campaign_id, row.task_id


async def test_ordinary_follow_dispatches_each_locked_tile_and_keeps_returned_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recompute groups, refollow lost/regraded carries, adopt live returned tiles."""
    group = cell(state="running", group=uuid4(), returns=2)
    grade = cell(state="finished", regraded=True)
    missing = cell(state="finished")
    returned = cell(state="open", returns=1)
    never_claimed = cell(state="open")
    completed = cell(state="open", returns=1, status="complete")
    claimed = cell(state="claimed", returns=1)
    rows = [group, grade, missing, returned, never_claimed, completed, claimed]
    lost_grade = lost(missing)
    ordinary = {key_of(row) for row in rows}
    outside, setup = uuid4(), uuid4()
    outside_key = (outside, uuid4())
    candidates = campaigns.FollowScoreCandidates(
        ordinary, {outside_key: None}, {setup}, set()
    )
    session = Reads(
        {
            FollowCell._fields: [rows],
            LostGrade._fields: [[lost(grade), lost_grade]],
        }
    )
    trace = Mock()
    record(trace, "execute", monkeypatch, session, AsyncMock(wraps=session.execute))
    record(trace, "hold_campaigns", monkeypatch, campaign_cells, AsyncMock())
    record(
        trace,
        "_lock_follow_tiles",
        monkeypatch,
        campaign_cells,
        AsyncMock(return_value=(set(), {outside_key})),
    )
    group_reopened = (group.campaign_id, uuid4())
    carry_reopened = (grade.campaign_id, uuid4())
    refused = {(*carry_reopened, grade.graded_trial): lost(grade)}
    record(
        trace,
        "recompute_cells",
        monkeypatch,
        campaign_cells,
        AsyncMock(return_value=({group.campaign_id}, {group_reopened})),
    )
    record(
        trace,
        "follow_carried",
        monkeypatch,
        campaign_cells,
        AsyncMock(
            return_value=(
                {grade.campaign_id, missing.campaign_id},
                {carry_reopened},
                refused,
            )
        ),
    )
    record(
        trace,
        "adopt_returned_locked",
        monkeypatch,
        campaign_cells,
        AsyncMock(return_value={returned.campaign_id}),
    )
    record(
        trace,
        "adopt_follow_tiles",
        monkeypatch,
        campaigns,
        AsyncMock(return_value={outside}),
    )

    job = uuid4()
    result = await campaign_cells.follow_jobs(session, [job], candidates=candidates)

    assert result == {
        setup,
        outside,
        group.campaign_id,
        grade.campaign_id,
        missing.campaign_id,
        returned.campaign_id,
    }
    assert [entry[0] for entry in trace.mock_calls] == [
        "hold_campaigns",
        "_lock_follow_tiles",
        "execute",
        "recompute_cells",
        "execute",
        "follow_carried",
        "adopt_returned_locked",
        "adopt_follow_tiles",
    ]
    trace.hold_campaigns.assert_awaited_once_with(
        session, {row.campaign_id for row in rows} | {outside}, any_status=True
    )
    trace._lock_follow_tiles.assert_awaited_once_with(
        session, ordinary, {outside_key: None}
    )
    trace.recompute_cells.assert_awaited_once_with(session, [group])
    trace.follow_carried.assert_awaited_once()
    call_session, carried, now = trace.follow_carried.await_args.args
    assert call_session is session
    assert carried == [grade, lost_grade]
    trace.adopt_returned_locked.assert_awaited_once_with(
        session, [key_of(returned)], now
    )
    trace.adopt_follow_tiles.assert_awaited_once_with(
        session, {outside_key, group_reopened, carry_reopened}, refused_grades=refused
    )
    (locked_read,) = session.asked[FollowCell._fields]
    (lost_read,) = session.asked[LostGrade._fields]
    assert tuple(col.key for col in locked_read._order_by_clauses) == (
        "campaign_id",
        "ordinal",
    )
    assert set(zip(*bound(lost_read)[-2:], strict=True)) == ordinary
    assert set(zip(*bound(locked_read)[-2:], strict=True)) == ordinary
    assert [job] in bound(locked_read)
