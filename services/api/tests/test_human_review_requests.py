"""Review work follows the committed scope, family and source job."""

from __future__ import annotations

from dataclasses import astuple, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import HumanReviewRequest

if TYPE_CHECKING:
    from ge_api.services.human_review_requests import Route

G, H, TASK, OTHER, JOB, PEER_JOB, ROUND, BENCHMARK = (uuid4() for _ in range(8))
PRIVATE = f"benchmark:{BENCHMARK}:owner:alice:deployment:launch"
SHARED = f"benchmark:{BENCHMARK}:deployment:launch"
STAMP = datetime(2026, 12, 16, tzinfo=UTC)


def _route(
    group: UUID,
    key: str,
    *,
    prepared: bool = False,
    has_round: bool = False,
    owner_only: bool = False,
) -> Route:
    """A reviewed member on its current worker, in its original launch deployment."""
    from ge_api.services.human_review_requests import Route

    return Route(
        group_id=group,
        task_id=TASK,
        job_id=JOB if group == G else PEER_JOB,
        deployment="worker",
        route_token=None,
        scope_key=key,
        task_org="acme",
        task_name="report",
        private_key=PRIVATE,
        shared_key=SHARED,
        owner_only=owner_only,
        prepared_at=STAMP if prepared else None,
        finished_at=None,
        retry_at=None,
        round_id=ROUND if has_round else None,
        pending=False,
    )


@pytest.mark.parametrize("owner_first", [True, False])
def test_first_round_and_launch_find_the_same_joiner(owner_first: bool) -> None:
    """Either event can commit first, even while the joining job is still running."""
    from ge_api.services.human_review_requests import resolve

    owner = HumanReviewRequest(
        request_id=1,
        source_table="run_group_tasks",
        reason="owner_created",
        group_id=G,
        task_id=TASK,
        created_at=STAMP,
    )
    first_round = HumanReviewRequest(
        request_id=2,
        source_table="human_review_collections",
        reason="round_created",
        collection_id=ROUND,
        scope_key=SHARED,
        custom_benchmark_id=BENCHMARK,
        task_id=TASK,
        task_org="acme",
        task_name="report",
        artifacts_pending=False,
        created_at=STAMP,
    )
    if owner_first:
        assert not resolve(owner, [_route(G, SHARED)])
        second = first_round
    else:
        assert not resolve(first_round, [])
        second = owner
    rows = resolve(second, [_route(G, SHARED, has_round=True)])
    assert [
        (
            row.source_request_id,
            row.group_id,
            row.task_id,
            row.deployment,
            row.scope_key,
        )
        for row in rows
    ] == [(second.request_id, G, TASK, "worker", SHARED)]


@pytest.mark.parametrize(
    ("owner_only", "another_pin"), [(False, False), (True, False), (False, True)]
)
def test_unrelated_pin_loss_keeps_both_sides_only_on_move(
    owner_only: bool, another_pin: bool
) -> None:
    """H still needs its private comparison when G moves despite a positive stamp."""
    from ge_api.services.human_review_requests import resolve

    loss = HumanReviewRequest(
        request_id=3,
        source_table="run_group_task_revisions",
        reason="pin_removed",
        group_id=G,
        task_id=OTHER,
        created_at=STAMP,
    )
    stayed = owner_only or another_pin
    rows = resolve(
        loss,
        [
            _route(
                G, PRIVATE if stayed else SHARED, prepared=True, owner_only=owner_only
            ),
            _route(H, PRIVATE, prepared=True, has_round=True),
        ],
    )
    assert {(row.group_id, row.scope_key, row.source_request_id) for row in rows} == (
        set() if stayed else {(H, PRIVATE, 3), (G, SHARED, 3)}
    )


@pytest.mark.parametrize("retry", [True, False])
def test_late_source_beats_equal_mark_and_follows_current_job(retry: bool) -> None:
    """An exact event survives an equal mark, even on a retained predecessor."""
    from ge_api.services.human_review_requests import resolve

    token = uuid4()
    if retry:
        change = HumanReviewRequest(
            request_id=9,
            source_table="run_group_attempt_executions",
            reason="retry_evaluated",
            group_id=G,
            task_id=TASK,
            slot_id=uuid4(),
            attempt_number=0,
            job_id=JOB,
            created_at=STAMP,
        )
    else:
        change = HumanReviewRequest(
            request_id=9,
            source_table="job_submissions",
            reason="job_finished",
            job_id=JOB,
            new_deployment="old",
            created_at=STAMP,
        )
    route = replace(
        _route(G, SHARED, prepared=True),
        route_token=token,
        finished_at=STAMP,
        retry_at=STAMP if retry else None,
    )
    rows = resolve(change, [route, replace(route, job_id=PEER_JOB)])
    assert [
        (r.source_job_id, r.source_route_token, r.deployment, r.reason) for r in rows
    ] == [(JOB, token, "worker", "retry_evaluated" if retry else "job_finished")]


def test_pending_older_round_survives_newer_clear() -> None:
    """Clearing round two must not erase round one's standing file retry."""
    from ge_api.services.human_review_requests import resolve

    newer = uuid4()
    clear = HumanReviewRequest(
        request_id=10,
        source_table="human_review_collections",
        reason="round_changed",
        collection_id=newer,
        scope_key=PRIVATE,
        submitted_by="alice",
        task_org="acme",
        task_name="report",
        task_id=TASK,
        custom_benchmark_id=BENCHMARK,
        artifacts_pending=False,
        created_at=STAMP,
        payload={
            "old_task_id": str(TASK),
            "old_task_org": "acme",
            "old_task_name": "report",
            "old_scope_key": PRIVATE,
            "old_artifacts_pending": True,
        },
    )
    route = _route(G, PRIVATE, prepared=True, has_round=True)
    rows = resolve(
        clear, [replace(route, pending=True), replace(route, round_id=newer)]
    )
    assert [(r.source_collection_id, r.reason) for r in rows] == [
        (ROUND, "artifacts_pending")
    ]


def test_seed_does_not_replay_settled_finish_but_finds_retained_decision() -> None:
    """An old prepared source needs an inventory discrepancy or fresh recovery work."""
    from datetime import timedelta

    from ge_api.services.human_review_requests import resolve

    seed = HumanReviewRequest(
        request_id=11,
        source_table="run_group_tasks",
        reason="seed_owner",
        group_id=G,
        task_id=TASK,
        created_at=STAMP,
    )
    route = replace(_route(G, SHARED, prepared=True), finished_at=STAMP)
    assert not resolve(seed, [route])
    late = replace(route, retry_at=STAMP + timedelta(seconds=1))
    assert [r.reason for r in resolve(seed, [late])] == ["retry"]


def test_unknown_request_is_left_for_recovery() -> None:
    """A rolling worker must not consume a source reason it cannot resolve."""
    from ge_api.services.human_review_requests import resolve

    request = HumanReviewRequest(
        request_id=12,
        source_table="run_group_tasks",
        reason="future_event",
        group_id=G,
        task_id=TASK,
        created_at=STAMP,
    )
    with pytest.raises(ValueError, match="future_event"):
        resolve(request, [])


async def test_busy_transfer_leaves_seed_and_all_requests_untouched() -> None:
    """Another worker owns this batch, so this session must not touch its work."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services.human_review_requests import expand_requests

    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = False
    await expand_requests(session, 25)
    session.get.assert_not_awaited()
    session.scalars.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_seed_page_resumes_with_distinct_tasks_of_the_same_group() -> None:
    """Persist both cursor fields and leave completion unset until the end."""
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import HumanReviewCaptureState
    from ge_api.services.human_review_requests import _seed

    session = AsyncMock(spec=AsyncSession)
    state = HumanReviewCaptureState(id=True)
    session.get.return_value = state
    first, second = sorted([TASK, OTHER])
    page = MagicMock()
    session.execute.return_value = page
    page.all.return_value = [(G, first)]
    await _seed(session, 1)
    assert state.seed_completed_at is None
    assert (state.seed_cursor_group_id, state.seed_cursor_task_id) == (G, first)
    page.all.return_value = [(G, second)]
    await _seed(session, 2)
    assert state.seed_completed_at is not None
    assert (state.seed_cursor_group_id, state.seed_cursor_task_id) == (G, second)
    await _seed(session, 2)
    assert [
        (row.group_id, row.task_id, row.reason)
        for call in session.add.call_args_list
        for row in call.args
    ] == [(G, first, "seed_owner"), (G, second, "seed_owner")]


async def test_one_failed_transfer_keeps_its_id_and_does_not_block_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deferring one request never consumes it or an intervening lower ID."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import HumanReviewCaptureState
    from ge_api.services import human_review_requests as requests

    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = True
    session.get.return_value = HumanReviewCaptureState(id=True, seed_completed_at=STAMP)
    bad, good = [
        HumanReviewRequest(
            request_id=n,
            source_table="job_submissions",
            reason="job_finished",
            job_id=JOB,
            new_deployment="worker",
            created_at=STAMP,
        )
        for n in [4, 6]
    ]
    session.scalars.return_value = [bad, good]
    monkeypatch.setattr(
        requests,
        "_routes",
        AsyncMock(side_effect=[RuntimeError(), [_route(G, SHARED)]]),
    )
    await requests.expand_requests(session, 25)
    assert [call.args[0].request_id for call in session.delete.await_args_list] == [6]
    assert [
        r.source_request_id
        for call in session.add_all.call_args_list
        for r in call.args[0]
    ] == [6]
    (defer,) = session.execute.await_args_list
    assert set(defer.args[0].compile().params.values()) == {4}
    session.commit.assert_awaited_once()


def test_pin_at_initial_launch_does_not_reopen_a_prepared_neighbour() -> None:
    """A fresh private group joins its round without moving another group."""
    from ge_api.services.human_review_requests import resolve

    pin = HumanReviewRequest(
        request_id=13,
        source_table="run_group_task_revisions",
        reason="pin_added",
        group_id=G,
        task_id=OTHER,
        created_at=STAMP,
    )
    rows = resolve(
        pin,
        [
            _route(G, PRIVATE, has_round=True),
            _route(H, PRIVATE, prepared=True, has_round=True),
        ],
    )
    assert [(row.group_id, row.reason) for row in rows] == [(G, "joining")]


def test_scope_change_between_round_keys_revisits_prepared_owners() -> None:
    """Moving a round invalidates both comparisons even with positive stamps."""
    from ge_api.services.human_review_requests import resolve

    change = HumanReviewRequest(
        request_id=14,
        source_table="human_review_collections",
        reason="round_changed",
        collection_id=ROUND,
        scope_key=SHARED,
        task_org="acme",
        task_name="report",
        task_id=TASK,
        custom_benchmark_id=BENCHMARK,
        artifacts_pending=False,
        created_at=STAMP,
        payload={
            "old_scope_key": PRIVATE,
            "old_task_org": "acme",
            "old_task_name": "report",
            "old_task_id": str(TASK),
            "old_artifacts_pending": False,
        },
    )
    rows = resolve(
        change,
        [
            _route(G, SHARED, prepared=True, has_round=True),
            _route(H, PRIVATE, prepared=True),
        ],
    )
    assert {(r.group_id, r.scope_key) for r in rows} == {(G, SHARED), (H, PRIVATE)}


async def test_unresolved_owners_reaches_past_failure_and_foreign_route(monkeypatch):
    """An untransferred tail can supply the oldest local owner without consuming it."""
    from unittest.mock import AsyncMock

    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services import human_review_requests as requests

    session = AsyncMock(spec=AsyncSession)
    batch = [
        HumanReviewRequest(
            source_table="job_submissions",
            reason="job_finished",
            request_id=n,
            job_id=JOB,
            new_deployment="worker",
            created_at=STAMP,
        )
        for n in [9, 6, 3]
    ]
    batch[0].source_table = "run_group_tasks"
    batch[0].reason = "owner_created"
    batch[0].group_id, batch[0].task_id = H, TASK
    batch[0].job_id = batch[0].new_deployment = None
    batch[1].job_id = PEER_JOB
    session.scalars.return_value = batch
    foreign = replace(_route(H, SHARED), deployment="elsewhere")
    local = _route(G, SHARED, prepared=True)
    monkeypatch.setattr(
        requests,
        "_route_batch",
        AsyncMock(side_effect=[SQLAlchemyError(), {6: [foreign], 3: [local, local]}]),
    )
    assert await requests.unresolved_owners(session, "worker") == {(G, TASK)}
    session.delete.assert_not_awaited()
    session.commit.assert_not_awaited()
    session.add_all.assert_not_called()


async def test_transfer_reconciles_preexisting_recipients_after_pin_loss(monkeypatch):
    """A scope move also repairs previously delivered destinations for the group."""
    from unittest.mock import AsyncMock

    from sqlalchemy import Update
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services import human_review_requests as requests

    session = AsyncMock(spec=AsyncSession)
    request = HumanReviewRequest(
        request_id=7,
        source_table="run_group_task_revisions",
        reason="pin_removed",
        group_id=G,
        task_id=OTHER,
        created_at=STAMP,
    )
    monkeypatch.setattr(
        requests,
        "_routes",
        AsyncMock(
            return_value=[
                _route(G, SHARED, prepared=True),
                _route(H, PRIVATE, prepared=True),
            ]
        ),
    )
    await requests._transfer(session, request)
    assert {r.group_id for r in session.add_all.call_args.args[0]} == {G, H}
    repairs = [
        c.args[0]
        for c in session.execute.await_args_list
        if isinstance(c.args[0], Update)
    ]
    assert len(repairs) == 1
    assignment, _, _ = str(repairs[0]).partition(" FROM ")
    assert assignment.startswith("UPDATE human_review_recipients SET ")
    assert "scope_key=" in assignment


async def test_unresolved_owners_batches_capture_routes() -> None:
    """Many pending finishes share one route query and savepoint."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services.human_review_requests import unresolved_owners

    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [
        HumanReviewRequest(
            request_id=n,
            source_table="job_submissions",
            reason="job_finished",
            job_id=uuid4(),
            new_deployment="worker",
            created_at=STAMP,
        )
        for n in range(1, 37)
    ]
    last = replace(_route(G, SHARED), job_id=session.scalars.return_value[-1].job_id)
    session.execute.return_value = [(36, *astuple(last))]
    assert await unresolved_owners(session, "worker") == {(G, TASK)}
    session.execute.assert_awaited_once()
    query = session.execute.await_args.args[0]
    assert list(range(1, 37)) in query.compile().params.values()
    session.begin_nested.assert_called_once()


async def test_review_route_binds_scale_with_columns() -> None:
    """A full 12k-task selection needs four owner binds across both membership arms."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.services.human_review_access import review_routes

    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = []
    owners = [(G, TASK), (H, OTHER)]
    await review_routes(session, owners)
    (call,) = session.execute.await_args_list
    bindings = list(
        call.args[0]
        .compile(compile_kwargs={"render_postcompile": True})
        .params.values()
    )
    assert bindings.count([G, H]) == bindings.count([TASK, OTHER]) == 2
