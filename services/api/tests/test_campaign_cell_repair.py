"""Unit tests of campaign attempt settlement and repair without a database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import Result
from selected_reads_support import Reads, asked, bound

from ge_api.db.tables import Campaign, TrialOutcome
from ge_api.services import campaign_cells as cells
from ge_api.services import campaign_comparison, campaigns, score_projection
from ge_api.services.lock_order import LockOrderError
from ge_core.ports.runner import RunStatus

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
CURRENT = ("group_id", "task_id", "job_id", "status", "awaiting")
OUTCOMES = (
    "group_id",
    "task_id",
    "trial_id",
    "job_id",
    "eligible",
    "score_reward",
    "outcome_class",
    "finished_at",
    "scored",
)


def uuid_arrays(statement: Any) -> list[list[UUID]]:
    """The UUID array arguments passed to a statement's pair or scope filters."""
    return [
        value
        for value in bound(statement)
        if isinstance(value, list) and all(isinstance(item, UUID) for item in value)
    ]


def assert_attempt_pairs(session: Reads, pairs: list[tuple[UUID, UUID]]) -> None:
    """Both attempts reads use the requested pairs, including replaced IDs."""
    (current,) = session.asked[CURRENT]
    (outcomes,) = session.asked[OUTCOMES]
    assert uuid_arrays(current) == [list(values) for values in zip(*pairs, strict=True)]
    expected = [list(values) for values in zip(*pairs, strict=True)]
    assert uuid_arrays(outcomes) == expected + expected
    scored = outcomes.selected_columns["scored"]
    assert "team_public" in bound(scored)
    assert "trials.trial_id = trial_outcomes.trial_id" in str(scored)
    assert any(
        clause.compare(TrialOutcome.authoritative.expression)
        for clause in outcomes._where_criteria
    )


async def test_failed_attempt_waiting_for_retry_stays_active() -> None:
    """A failed current job waiting for an automatic retry does not reopen its cell."""
    pair = (uuid4(), uuid4())
    job = uuid4()
    session = Reads({CURRENT: [[(*pair, job, RunStatus.FAILED, True)]], OUTCOMES: [[]]})

    seen = await cells._attempts(session, [pair])

    assert seen[pair].active is True
    assert seen[pair].started is True
    assert seen[pair].cancelled is False
    assert seen[pair].job_id == job
    assert seen[pair].scores == []
    assert_attempt_pairs(session, [pair])


def outcome(
    pair: tuple[UUID, UUID],
    trial: UUID,
    job: UUID,
    *,
    reward: float | None,
    eligible: bool = True,
    scored: bool = True,
    kind: str = "scored",
    at: datetime = NOW,
) -> tuple[Any, ...]:
    """The authoritative outcome read's nine columns, as stored by grading."""
    return (*pair, trial, job, eligible, reward, kind, at, scored)


async def test_attempts_keep_current_jobs_scores_and_first_failure_by_pair() -> None:
    """Current jobs take precedence, and grades remain grouped by exact pair."""
    first, second, third = [(uuid4(), uuid4()) for _ in range(3)]
    cancelled, pending, running, failed = (uuid4() for _ in range(4))
    one, two, rejected, later, no_reward = (uuid4() for _ in range(5))
    session = Reads(
        {
            CURRENT: [
                [
                    (*first, cancelled, RunStatus.CANCELLED, False),
                    (*first, running, RunStatus.RUNNING, False),
                    (*first, pending, RunStatus.SUCCEEDED, False),
                    (*second, failed, RunStatus.FAILED, False),
                ]
            ],
            OUTCOMES: [
                [
                    outcome(first, one, cancelled, reward=0.25),
                    outcome(
                        first,
                        two,
                        running,
                        reward=0.75,
                        eligible=False,
                        at=NOW + timedelta(seconds=1),
                    ),
                    outcome(
                        second,
                        rejected,
                        failed,
                        reward=0.1,
                        scored=False,
                        eligible=False,
                        kind="unscored",
                    ),
                    outcome(
                        second,
                        later,
                        failed,
                        reward=None,
                        scored=False,
                        eligible=False,
                        kind="failed",
                    ),
                    outcome(
                        third,
                        no_reward,
                        failed,
                        reward=None,
                        scored=False,
                        eligible=False,
                        kind="failed",
                    ),
                ]
            ],
        }
    )

    seen = await cells._attempts(session, [first, second, third])

    assert (seen[first].active, seen[first].started, seen[first].cancelled) == (
        True,
        True,
        True,
    )
    assert seen[first].job_id == running
    assert seen[first].scores == [
        (NOW, one, cancelled, 0.25),
        (NOW + timedelta(seconds=1), two, running, 0.75),
    ]
    assert seen[first].uncounted is True
    assert seen[second].failure == "not_comparable"
    assert seen[second].active is False
    assert seen[third].failure == "failed"
    assert seen[third].scores == []
    assert_attempt_pairs(session, [first, second, third])


class CellRow(NamedTuple):
    """The full stored cell tuple read by recomputation."""

    campaign_id: UUID
    task_id: UUID
    group_id: UUID
    state: str
    job_id: UUID | None
    trial_id: UUID | None
    reward: float | None
    finished_at: datetime | None
    last_failure: str | None
    n_attempts: int


def pending_cell(*, state: str = "claimed", job: UUID | None = None) -> CellRow:
    """A claimed or running cell awaiting its two attempts."""
    return CellRow(uuid4(), uuid4(), uuid4(), state, job, None, None, None, None, 2)


@pytest.mark.parametrize(
    ("started", "state", "expected"),
    [
        (False, "claimed", "claimed"),
        (True, "claimed", "running"),
        (False, "running", "running"),
    ],
)
def test_active_attempt_preserves_or_advances_cell_state(
    started: bool, state: str, expected: str
) -> None:
    """Pending retries never regress a running cell to claimed."""
    cell = pending_cell(state=state)
    job = uuid4()
    attempts = cells._Attempts(active=True, started=started, job_id=job)

    changes = cells._next_cell(cell, attempts, NOW)

    assert changes == {
        **({"state": expected} if state != expected else {}),
        "job_id": job,
        "updated_at": NOW,
    }


@pytest.mark.parametrize(
    ("failure", "cancelled", "expected"),
    [
        ("not_comparable", True, "not_comparable"),
        (None, True, "cancelled"),
        (None, False, "failed"),
    ],
)
def test_inactive_attempt_releases_cell_with_reason(
    failure: str | None, cancelled: bool, expected: str
) -> None:
    """Returned cells clear their old launch and keep the first reason."""
    result = cells._next_cell(
        pending_cell(state="running"),
        cells._Attempts(failure=failure, cancelled=cancelled),
        NOW,
    )

    assert result["state"] == "open"
    assert result["last_failure"] == expected
    assert result["updated_at"] == NOW
    assert all(
        result[key] is None
        for key in (
            "contributor_user_id",
            "contributor_ref",
            "contributor_label",
            "group_id",
            "join_key",
            "job_id",
            "trial_id",
            "reward",
            "claimed_at",
            "finished_at",
        )
    )
    assert result["return_count"].right.value == 1
    assert result["return_count"].left.key == "return_count"


async def test_recompute_writes_only_changed_cells_and_returns_new_version_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finish scored groups, leave matched cells unchanged, and reopen failed ones."""
    ready, unchanged, failed = (
        pending_cell(),
        pending_cell(job=uuid4()),
        pending_cell(state="running"),
    )
    one, two, job_one, job_two = (uuid4() for _ in range(4))
    entries = {
        (ready.group_id, ready.task_id): cells._Attempts(
            scores=[
                (NOW, one, job_one, 0.25),
                (NOW + timedelta(seconds=1), two, job_two, 0.75),
            ],
            uncounted=True,
        ),
        (unchanged.group_id, unchanged.task_id): cells._Attempts(
            active=True, job_id=unchanged.job_id
        ),
    }
    attempts = AsyncMock(return_value=entries)
    reopened = (failed.campaign_id, failed.task_id)
    newer = (failed.campaign_id, uuid4())
    follow = AsyncMock(return_value={reopened: newer})
    monkeypatch.setattr(cells, "_attempts", attempts)
    monkeypatch.setattr(cells, "follow_new_versions", follow)
    session = Reads({})

    touched, reopened_keys = await cells.recompute_cells(
        session, [ready, unchanged, failed]
    )

    attempts.assert_awaited_once_with(
        session, [(row.group_id, row.task_id) for row in (ready, unchanged, failed)]
    )
    follow.assert_awaited_once_with(session, [reopened])
    assert touched == {ready.campaign_id, unchanged.campaign_id, failed.campaign_id}
    assert reopened_keys == {newer}
    first, second = session.asked[("update", "CampaignTask")]
    params = first.compile().params
    assert params["state"] == "finished"
    assert params["reward"] == 0.5
    assert params["trial_id"] == one and params["job_id"] == job_one
    assert params["finished_at"] == NOW + timedelta(seconds=1)
    assert params["last_failure"] == "not_comparable"
    assert {ready.campaign_id, ready.task_id} <= set(bound(first))
    assert second.compile().params["state"] == "open"
    assert second.compile().params["last_failure"] == "failed"
    assert {failed.campaign_id, failed.task_id} <= set(bound(second))
    assert unchanged.task_id not in bound(first) + bound(second)


class ReturnedGroup(NamedTuple):
    """A scored own group returned in original group creation order."""

    campaign_id: UUID
    task_id: UUID
    group_id: UUID
    n_attempts: int
    submitted_by: str
    created_at: datetime
    display_name: str | None


@pytest.mark.parametrize("with_tiles", [False, True])
async def test_no_returned_groups_means_no_finished_lookup(
    monkeypatch: pytest.MonkeyPatch, with_tiles: bool
) -> None:
    """Empty keys or no scored group restore nothing and skip the attempt read."""
    tiles = [(uuid4(), uuid4())] if with_tiles else []
    session = Reads({ReturnedGroup._fields: [[]]})
    finished = AsyncMock()
    monkeypatch.setattr(cells, "finished_cells", finished)

    assert await cells.returned_finished_tiles(session, tiles) == {}

    assert bool(session.asked) is with_tiles
    finished.assert_not_awaited()
    if with_tiles:
        (query,) = session.asked[ReturnedGroup._fields]
        assert uuid_arrays(query) == [[tiles[0][0]], [tiles[0][1]]]


async def test_restore_first_fully_finished_own_group_and_credit() -> None:
    """The earliest complete group wins over incomplete and later complete groups."""
    campaign, task, other = uuid4(), uuid4(), uuid4()
    closest, chosen, later, partial = (uuid4() for _ in range(4))
    group_rows = [
        ReturnedGroup(campaign, task, closest, 2, "earlier", NOW, "Earlier"),
        ReturnedGroup(
            campaign, task, chosen, 2, "chosen", NOW + timedelta(seconds=1), " Chosen "
        ),
        ReturnedGroup(
            campaign, task, later, 1, "later", NOW + timedelta(seconds=2), "Later"
        ),
        ReturnedGroup(campaign, other, partial, 2, "earlier", NOW, None),
    ]
    one, two, first_job, second_job = (uuid4() for _ in range(4))
    session = Reads(
        {
            ReturnedGroup._fields: [group_rows],
            CURRENT: [[]],
            OUTCOMES: [
                [
                    outcome((closest, task), uuid4(), uuid4(), reward=1.0),
                    outcome((chosen, task), one, first_job, reward=0.25),
                    outcome(
                        (chosen, task),
                        two,
                        second_job,
                        reward=0.75,
                        at=NOW + timedelta(seconds=1),
                    ),
                    outcome((later, task), uuid4(), uuid4(), reward=1.0),
                    outcome((partial, other), uuid4(), uuid4(), reward=1.0),
                ]
            ],
        }
    )
    tiles = [(campaign, task), (campaign, other)]

    touched = await cells.adopt_returned_locked(session, tiles, NOW)

    assert touched == {campaign}
    (write,) = session.asked[("update", "CampaignTask")]
    params = write.compile().params
    assert params["group_id"] == chosen
    assert params["reward"] == 0.5
    assert params["trial_id"] == one and params["job_id"] == first_job
    assert params["contributor_user_id"] == "chosen"
    assert params["contributor_label"] == "Chosen"
    assert (
        params["contributor_ref"]
        == sha256(f"{campaign}:chosen".encode()).hexdigest()[:16]
    )
    assert params["claimed_at"] == NOW + timedelta(seconds=1)
    assert params["join_key"] is None
    assert params["updated_at"] == NOW
    assert {campaign, task} <= set(bound(write))
    assert other not in bound(write)
    (read,) = session.asked[ReturnedGroup._fields]
    assert uuid_arrays(read) == [[campaign, campaign], [task, other]]
    assert tuple(col.key for col in read._order_by_clauses) == (
        "campaign_id",
        "ordinal",
        "created_at",
        "group_id",
    )
    assert_attempt_pairs(session, [(row.group_id, row.task_id) for row in group_rows])


@pytest.mark.parametrize("explicit", [False, True])
async def test_returned_repair_requests_only_its_scope_and_skips_locked_tiles(
    monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    """The repair requests eligible tile locks and hands the held rows to adoption."""
    campaign, task = uuid4(), uuid4()
    session = Reads({("campaign_id", "task_id"): [[(campaign, task)]]})
    adopt = AsyncMock(return_value={campaign})
    monkeypatch.setattr(cells, "adopt_returned_locked", adopt)
    scope = [campaign] if explicit else None

    assert await cells.readopt_open_returned(session, NOW, scope) == {campaign}

    adopt.assert_awaited_once_with(session, [(campaign, task)], NOW)
    (query,) = session.asked[("campaign_id", "task_id")]
    assert uuid_arrays(query) == ([[campaign]] if explicit else [])
    assert query._for_update_arg.skip_locked is True
    assert tuple(col.key for col in query._order_by_clauses) == (
        "campaign_id",
        "ordinal",
    )


class ScalarResult(Result):
    """An execute result whose RETURNING yields zero or one scalar."""

    def scalar_one_or_none(self) -> Any:
        """Return the sole scalar, None if absent, and reject too many rows."""
        if not self.rows:
            return None
        if len(self.rows) != 1:
            raise sa.exc.MultipleResultsFound()
        return self.rows[0][0]


async def test_no_version_moves_for_empty_keys() -> None:
    """An empty reopen has no reads, updates or queued publications."""
    session = Reads({})

    assert await cells.follow_new_versions(session, []) == {}
    assert not session.asked and not session.added


async def test_version_moves_remap_only_successful_open_tiles_and_queue_recount() -> (
    None
):
    """A conflicting newer tile retains the old key; only a real move queues an ask."""
    moved, conflict, alone = [(uuid4(), uuid4()) for _ in range(3)]
    new, conflicting = uuid4(), uuid4()
    session = Reads(
        {
            ("campaign_id", "task_id", "task_id_1"): [
                [(*moved, new), (*conflict, conflicting)]
            ],
            ("update", "CampaignTask"): [ScalarResult([(new,)]), ScalarResult()],
        }
    )

    result = await cells.follow_new_versions(session, [moved, conflict, alone])

    assert result == {moved: (moved[0], new), conflict: conflict, alone: alone}
    (read,) = session.asked[("campaign_id", "task_id", "task_id_1")]
    assert uuid_arrays(read) == [
        [moved[0], conflict[0], alone[0]],
        [moved[1], conflict[1], alone[1]],
    ]
    writes = session.asked[("update", "CampaignTask")]
    for statement, key, newest in zip(
        writes, (moved, conflict), (new, conflicting), strict=True
    ):
        params = statement.compile().params
        assert params["task_id"] == newest
        assert params["return_count"] == 0
        assert params["last_failure"] is None
        assert {*key, "open"} <= set(bound(statement))
    (ask,) = session.added
    assert ask.job_ids == [] and ask.campaign_ids == [moved[0]]


@pytest.mark.parametrize("grown", [False, True])
async def test_added_members_recounts_only_campaigns_that_grew(grown: bool) -> None:
    """Append members; update totals only for campaigns with inserted rows."""
    first, second = uuid4(), uuid4()
    session = Reads({("insert", "CampaignTask"): [[second, second] if grown else []]})

    await cells.follow_added_members(session, [first, second])

    (insert,) = session.asked[("insert", "CampaignTask")]
    assert uuid_arrays(insert) == [[first, second]]
    assert "open" in bound(insert)
    assert ["starting", "filling", "open"] in bound(insert)
    if grown:
        (update,) = session.asked[("update", "Campaign")]
        assert uuid_arrays(update) == [[second]]
        assert any(getattr(key, "key", key) == "task_total" for key in update._values)
    else:
        assert ("update", "Campaign") not in session.asked


async def test_no_member_add_when_no_campaign_was_requested() -> None:
    """An empty member follow does no database work."""
    session = Reads({})
    await cells.follow_added_members(session, [])
    assert not session.asked


@pytest.mark.parametrize(
    ("all_live", "any_status", "statuses"),
    [
        (True, False, ["filling", "open"]),
        (False, False, ["starting", "filling", "open"]),
        (False, True, None),
    ],
)
async def test_campaign_hold_requests_key_share_for_the_exact_scope(
    monkeypatch: pytest.MonkeyPatch,
    all_live: bool,
    any_status: bool,
    statuses: list[str] | None,
) -> None:
    """Record requested key shares, with live/pinned/explicit historical scopes."""
    campaign, held = uuid4(), uuid4()
    session = Reads({("campaign_id",): [[held] if all_live else [campaign]]})
    note = Mock()
    monkeypatch.setattr(cells, "note_key_shares", note)
    scope = None if all_live else [campaign]

    condition = await cells.hold_campaigns(session, scope, any_status=any_status)

    (query,) = session.asked[("campaign_id",)]
    assert query._for_update_arg.read is True
    assert query._for_update_arg.key_share is True
    assert uuid_arrays(query) == ([] if all_live else [[campaign]])
    assert (
        (statuses in bound(query))
        if statuses is not None
        else not any(
            isinstance(value, list) and "open" in value for value in bound(query)
        )
    )
    assert bound(condition) == bound(query)
    note.assert_called_once_with(session, [held] if all_live else [campaign])


def attach(
    trace: Mock, owner: Any, name: str, op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Put each boundary call on the same ordered trace."""
    trace.attach_mock(op, name)
    monkeypatch.setattr(owner, name, op)


RECOUNT_COLUMNS = ("fired", "campaign_id", "status", "published_at")


class RecountReads(Reads):
    """Answer the selected recount CTE/union only for requested campaign IDs."""

    def __init__(self, results: list[tuple[Any, ...]]) -> None:
        """Keep changed campaign rows in the mock, with a sync session for the wake."""
        super().__init__({})
        self.results = results
        self.sync_session = object()

    async def execute(self, statement: Any, *_args: object) -> Result:
        """Filter recount rows by their UUID scope; delegate other statements."""
        if (
            hasattr(statement, "selected_columns")
            and tuple(statement.selected_columns.keys()) == RECOUNT_COLUMNS
        ):
            self.asked[RECOUNT_COLUMNS].append(statement)
            (scope,) = uuid_arrays(statement)
            return Result(row for row in self.results if row[1] in scope)
        return await super().execute(statement, *_args)


async def test_recount_wakes_fired_jobs_and_asks_only_unpublished_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settle under campaign holds, wake on firing, and queue only due publications."""
    fired, due, published, unrelated = (uuid4() for _ in range(4))
    session = RecountReads(
        [
            (True, fired, "open", None),
            (False, due, "complete", None),
            (False, published, "complete", NOW),
            (False, unrelated, "complete", None),
        ]
    )
    trace = Mock()
    attach(trace, session, "execute", AsyncMock(wraps=session.execute), monkeypatch)
    attach(trace, session, "add", Mock(wraps=session.add), monkeypatch)
    attach(trace, score_projection, "project_before_locks", AsyncMock(), monkeypatch)
    attach(trace, cells, "lock_campaigns", AsyncMock(), monkeypatch)
    attach(trace, cells, "wake_dispatcher_on_commit", Mock(), monkeypatch)
    attach(
        trace,
        campaign_comparison,
        "mark_campaign_comparisons",
        AsyncMock(),
        monkeypatch,
    )

    await cells.recount_campaigns(
        session, {fired, due, published}, comparison_changed={due}
    )

    assert [entry[0] for entry in trace.mock_calls] == [
        "project_before_locks",
        "lock_campaigns",
        "execute",
        "execute",
        "wake_dispatcher_on_commit",
        "add",
        "mark_campaign_comparisons",
    ]
    trace.project_before_locks.assert_awaited_once_with(session)
    trace.lock_campaigns.assert_awaited_once_with(session, {fired, due, published})
    trace.wake_dispatcher_on_commit.assert_called_once_with(session.sync_session)
    trace.mark_campaign_comparisons.assert_awaited_once_with(session, campaigns={due})
    (ask,) = session.added
    assert ask.campaign_ids == [due] and ask.job_ids == []
    (write,) = session.asked[("update", "Campaign")]
    assert any(
        isinstance(value, list) and set(value) == {fired, due, published}
        for value in bound(write)
    )
    (recount,) = session.asked[RECOUNT_COLUMNS]
    assert isinstance(recount, sa.CompoundSelect)
    assert set(uuid_arrays(recount)[0]) == {fired, due, published}


async def test_recount_without_settling_or_publish_asks_disables_both_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish drain's recount does not fire or complete another campaign."""
    campaign = uuid4()
    session = RecountReads([])
    monkeypatch.setattr(score_projection, "project_before_locks", AsyncMock())
    monkeypatch.setattr(cells, "lock_campaigns", AsyncMock())
    wake = Mock()
    monkeypatch.setattr(cells, "wake_dispatcher_on_commit", wake)

    await cells.recount_campaigns(
        session, [campaign], settle=False, ask_for_publish=False
    )

    (query,) = session.asked[RECOUNT_COLUMNS]
    assert isinstance(query, sa.Select)
    assert "team_public" in bound(query)
    assert "trials.trial_id = campaign_tasks.trial_id" in str(query)
    (cte,) = query.get_final_froms()
    assert isinstance(cte, sa.CTE) and isinstance(cte.element, sa.Update)
    assert cte.element._values is not None
    status = next(
        value
        for key, value in cte.element._values.items()
        if getattr(key, "key", key) == "status"
    )
    assert len(status.whens) == 2
    assert all(
        isinstance(condition, sa.sql.elements.False_) for condition, _ in status.whens
    )
    assert uuid_arrays(query) == [[campaign]]
    assert not session.added and ("update", "Campaign") not in session.asked
    wake.assert_not_called()


class SavepointReads(Reads):
    """Record a savepoint's release/rollback, and ensure a replay ask is outside it."""

    def __init__(self, trace: Mock) -> None:
        """Create an empty session whose operation order is observable."""
        super().__init__({})
        self.trace = trace
        self.depth = 0

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        """Release on success, roll back and re-raise on failure, like a savepoint."""
        self.trace.begin()
        self.depth += 1
        try:
            yield
        except BaseException:
            self.trace.rollback_savepoint()
            raise
        else:
            self.trace.release()
        finally:
            self.depth -= 1

    async def execute(self, statement: Any, *_args: object) -> Result:
        """Keep the replay ask only in the outer transaction."""
        assert asked(statement)[0] == ("insert", "CampaignFollowAsk")
        assert self.depth == 0
        self.trace.ask()
        return await super().execute(statement, *_args)


async def test_empty_queued_follow_does_no_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No job, extra or family means no savepoint, read or comparison mark."""
    trace = Mock()
    session = SavepointReads(trace)
    mark = AsyncMock()
    monkeypatch.setattr(campaign_comparison, "mark_campaign_comparisons", mark)

    assert await cells.follow_queued_jobs(session, []) is False

    assert trace.mock_calls == []
    assert not session.asked
    mark.assert_not_awaited()


@pytest.mark.parametrize("adding", [False, True])
async def test_queued_follow_reuses_candidates_and_adds_before_recount(
    monkeypatch: pytest.MonkeyPatch, adding: bool
) -> None:
    """The follow and recount have separate savepoints; member adds precede recount."""
    moved, comparison, extra, job = (uuid4() for _ in range(4))
    extras = [extra] if adding else []
    families = [("acme", "alpha")]
    candidates = campaigns.FollowScoreCandidates(
        {(moved, uuid4())}, {}, set(), {comparison}
    )
    trace = Mock()
    session = SavepointReads(trace)
    attach(
        trace,
        cells,
        "read_follow_candidates",
        AsyncMock(return_value=candidates),
        monkeypatch,
    )
    attach(trace, cells, "follow_jobs", AsyncMock(return_value={moved}), monkeypatch)
    attach(trace, cells, "lock_campaigns", AsyncMock(), monkeypatch)
    attach(trace, cells, "follow_added_members", AsyncMock(), monkeypatch)
    attach(trace, cells, "recount_campaigns", AsyncMock(), monkeypatch)
    attach(
        trace,
        campaign_comparison,
        "mark_campaign_comparisons",
        AsyncMock(),
        monkeypatch,
    )

    result = await cells.follow_queued_jobs(
        session, [job], extras, families, withdrawing=True, adding=adding
    )

    assert result is adding
    assert trace.mock_calls == [
        call.begin(),
        call.read_follow_candidates(session, [job], families, withdrawing=True),
        call.follow_jobs(
            session, [job], extras, families, withdrawing=True, candidates=candidates
        ),
        call.release(),
        call.begin(),
        call.lock_campaigns(session, {moved, *extras}, ending=adding),
        *([call.follow_added_members(session, extras)] if adding else []),
        call.recount_campaigns(session, {moved}),
        call.release(),
        call.mark_campaign_comparisons(
            session,
            campaigns={moved, comparison, *extras},
            jobs=[job],
            withdrawing=True,
        ),
    ]
    assert not session.asked


async def test_queued_follow_lock_order_error_propagates_without_replay_ask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock-order violation cannot become a best-effort deferred repair."""
    extra = uuid4()
    trace = Mock()
    session = SavepointReads(trace)
    attach(
        trace,
        cells,
        "lock_campaigns",
        AsyncMock(side_effect=LockOrderError("order")),
        monkeypatch,
    )
    attach(
        trace,
        campaign_comparison,
        "mark_campaign_comparisons",
        AsyncMock(),
        monkeypatch,
    )

    with pytest.raises(LockOrderError, match="order"):
        await cells.follow_queued_jobs(session, [], [extra])

    assert trace.mock_calls == [
        call.begin(),
        call.lock_campaigns(session, {extra}, ending=True),
        call.rollback_savepoint(),
    ]
    assert not session.asked


async def test_recount_failure_saves_replay_ask_after_savepoint_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed recount preserves discovered campaign IDs, jobs and family pairs."""
    job, moved, extra, comparison = (uuid4() for _ in range(4))
    families = [("acme", "alpha"), ("z", "beta")]
    candidates = campaigns.FollowScoreCandidates(set(), {}, {moved}, {comparison})
    trace = Mock()
    session = SavepointReads(trace)
    attach(
        trace,
        cells,
        "read_follow_candidates",
        AsyncMock(return_value=candidates),
        monkeypatch,
    )
    attach(trace, cells, "follow_jobs", AsyncMock(return_value={moved}), monkeypatch)
    attach(trace, cells, "lock_campaigns", AsyncMock(), monkeypatch)
    attach(
        trace,
        cells,
        "recount_campaigns",
        AsyncMock(side_effect=RuntimeError("failed")),
        monkeypatch,
    )
    attach(
        trace,
        campaign_comparison,
        "mark_campaign_comparisons",
        AsyncMock(),
        monkeypatch,
    )

    assert await cells.follow_queued_jobs(session, [job], [extra], families) is False

    assert trace.mock_calls == [
        call.begin(),
        call.read_follow_candidates(session, [job], families, withdrawing=False),
        call.follow_jobs(
            session, [job], [extra], families, withdrawing=False, candidates=candidates
        ),
        call.release(),
        call.begin(),
        call.lock_campaigns(session, {moved, extra}, ending=True),
        call.recount_campaigns(session, {moved}),
        call.rollback_savepoint(),
        call.ask(),
        call.mark_campaign_comparisons(
            session, campaigns={moved, extra, comparison}, jobs=[job], withdrawing=True
        ),
    ]
    (ask,) = session.asked[("insert", "CampaignFollowAsk")]
    assert uuid_arrays(ask) == [[job], [moved]]
    assert ["acme", "z"] in bound(ask) and ["alpha", "beta"] in bound(ask)


async def test_extra_only_lock_failure_leaves_retry_to_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without jobs, families or moved campaigns an extra-only miss queues no ask."""
    extra = uuid4()
    trace = Mock()
    session = SavepointReads(trace)
    attach(
        trace,
        cells,
        "lock_campaigns",
        AsyncMock(side_effect=RuntimeError("failed")),
        monkeypatch,
    )
    attach(
        trace,
        campaign_comparison,
        "mark_campaign_comparisons",
        AsyncMock(),
        monkeypatch,
    )

    assert await cells.follow_queued_jobs(session, [], [extra], adding=True) is False

    assert not session.asked
    assert trace.mock_calls == [
        call.begin(),
        call.lock_campaigns(session, {extra}, ending=True),
        call.rollback_savepoint(),
        call.mark_campaign_comparisons(
            session, campaigns={extra}, jobs=[], withdrawing=False
        ),
    ]


async def test_adopt_scored_passes_ordinal_scope_and_skip_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ordinal-restricted adoption considers only existing open pinned tiles."""
    campaign, other = uuid4(), uuid4()
    session = Reads({})
    ordinals = [2, 7]
    hold = AsyncMock(return_value=Campaign.campaign_id == campaign)
    adopt = AsyncMock(return_value={other})
    monkeypatch.setattr(campaigns, "hold_campaigns", hold)
    monkeypatch.setattr(campaigns, "_adopt_open_tasks", adopt)

    assert await campaigns.adopt_scored(
        session, [campaign], ordinals=ordinals, skip_locked=True
    ) == {other}

    hold.assert_awaited_once_with(session, [campaign])
    adopt.assert_awaited_once()
    assert adopt.await_args is not None
    args, kwargs = adopt.await_args
    assert args[0] is session
    assert isinstance(args[1].element, sa.Select)
    assert tuple(args[1].c.keys()) == ("campaign_id", "task_id")
    assert campaign in bound(args[1])
    assert [2, 7] in bound(args[1]) and "open" in bound(args[1])
    assert kwargs == {"starting": None, "skip_locked": True}
