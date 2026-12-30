"""The rounds route logs why it builds live, not from its stored page (no DB)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from custom_benchmarks_unit_support import benchmark as make_benchmark
from fastapi import HTTPException

from ge_api.db.tables import StoredBenchmarkRounds
from ge_api.routers import custom_benchmarks as router_mod
from ge_api.services import custom_benchmark_run_scores as scores
from ge_api.services import stored_leaderboard
from ge_api.services.custom_benchmark_run_scores import CustomBenchmarkRounds
from ge_core.ports.identity import Principal, Role

BENCHMARK_ID = uuid4()
PRINCIPAL = Principal(user_id="user-1", role=Role.CONTRIBUTOR, display_name="user-1")


def _header() -> StoredBenchmarkRounds:
    """A stored header shaped as `rebuild_benchmark` writes it."""
    return StoredBenchmarkRounds(
        benchmark_id=BENCHMARK_ID,
        computed_at=datetime(2026, 12, 11, tzinfo=UTC),
        generation=17,
        unattributed_failures=[],
        trial_ids=[],
        run_group_ids=[],
        named_run_group_ids=[],
        task_ids=[],
        page_trial_ids=[],
    )


def _rounds() -> CustomBenchmarkRounds:
    """An empty page of rounds, as either read returns it."""
    return CustomBenchmarkRounds(rows=[], total=0, unattributed=[])


async def _read(monkeypatch, caplog, *, header, covered=True, stored=None):
    """Call the handler with every read mocked; return the stored and live mocks."""
    session = AsyncMock()
    session.get.return_value = header
    settings: Any = SimpleNamespace(max_page_size=100)
    stored_page = AsyncMock(return_value=stored)
    live = AsyncMock(return_value=_rounds())
    monkeypatch.setattr(
        router_mod,
        "owned_detail",
        AsyncMock(
            return_value=SimpleNamespace(
                benchmark=make_benchmark(benchmark_id=BENCHMARK_ID)
            )
        ),
    )
    monkeypatch.setattr(
        scores, "viewer_may_read_stored_page", AsyncMock(return_value=covered)
    )
    monkeypatch.setattr(scores, "stored_rounds_page", stored_page)
    monkeypatch.setattr(router_mod, "custom_benchmark_rounds", live)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    await router_mod.list_benchmark_rounds(
        BENCHMARK_ID,
        PRINCIPAL,
        session,
        settings,
        group_id=None,
        limit=50,
        offset=0,
    )
    return stored_page, live


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header", "covered", "reads_store", "reason"),
    [
        (None, True, False, "rounds_missing"),
        (_header(), False, False, "rounds_viewer"),
        (_header(), True, True, "rounds_raced"),
    ],
)
async def test_each_live_fallback_of_the_rounds_route_logs_its_reason(
    monkeypatch, caplog, header, covered, reads_store, reason
) -> None:
    """No header, an uncovered viewer and a covered stored-page miss each log their own
    `leaderboard_live_read` reason, and still build the page live."""
    stored_page, live = await _read(monkeypatch, caplog, header=header, covered=covered)

    assert caplog.messages == [
        f"leaderboard_live_read kind=benchmark owner={BENCHMARK_ID} reason={reason}"
    ]
    assert stored_page.await_count == int(reads_store)
    live.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_stored_rounds_page_hit_logs_nothing_and_builds_nothing_live(
    monkeypatch, caplog
) -> None:
    """A covered viewer whose stored page answers is not a live read."""
    _, live = await _read(monkeypatch, caplog, header=_header(), stored=_rounds())

    assert caplog.messages == []
    live.assert_not_awaited()


@pytest.mark.asyncio
async def test_rounds_snapshot_precedes_authorization_even_for_a_refused_viewer(
    monkeypatch,
) -> None:
    """A denied reader gets the existing 404 and never reaches header lookup."""
    session = AsyncMock()
    message = f"no custom benchmark {BENCHMARK_ID}"

    async def denied(*args):
        """Record the statements at authorization, before any page query."""
        assert [call[0] for call in session.mock_calls] == ["execute"]
        command = str(session.execute.await_args.args[0]).upper()
        assert command == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        raise router_mod.CustomBenchmarkNotFound(message)

    monkeypatch.setattr(router_mod, "owned_detail", denied)
    with pytest.raises(HTTPException) as error:
        await router_mod.list_benchmark_rounds(
            BENCHMARK_ID, PRINCIPAL, session, Mock(max_page_size=100)
        )
    assert (error.value.status_code, error.value.detail) == (404, message)
    session.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_rounds_freeze_the_authorized_generation_before_coverage(
    monkeypatch,
) -> None:
    """A refresh of the ORM instance cannot change the page the viewer may read."""
    session, header = AsyncMock(), _header()
    saved, task = uuid4(), uuid4()
    header.page_trial_ids = [saved]
    header.task_ids = [task]
    session.get.return_value = header
    stored = AsyncMock(return_value=_rounds())

    async def authorize(_session, _principal, _benchmark, coverage):
        """Simulate replacement by a header with the same computed_at."""
        stored.assert_not_awaited()
        assert list(coverage.page_trial_ids) == [saved]
        header.generation += 1
        header.page_trial_ids.append(uuid4())
        header.task_ids.clear()
        return True

    monkeypatch.setattr(router_mod, "owned_detail", AsyncMock())
    monkeypatch.setattr(scores, "viewer_may_read_stored_page", authorize)
    monkeypatch.setattr(scores, "stored_rounds_page", stored)
    await router_mod.list_benchmark_rounds(
        BENCHMARK_ID, PRINCIPAL, session, Mock(max_page_size=100)
    )
    assert stored.await_args is not None
    held = stored.await_args.args[1]
    assert held.generation == 17 and held.computed_at == header.computed_at
    assert list(held.page_trial_ids) == [saved]
    assert list(held.task_ids) == [task]


@pytest.mark.parametrize(
    ("case", "hit"),
    [
        ("graded", True),
        ("ungraded", True),
        ("filtered", True),
        ("private", False),
        ("archived", False),
        ("deleting", False),
        ("hidden_slot", False),
        ("no_trials", False),
        ("null_task", False),
        ("inaccessible_trial", False),
        ("missing_run", False),
        ("extra_run", False),
    ],
)
async def test_public_rounds_separate_trial_tasks_from_slot_access(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    hit: bool,
) -> None:
    """Readable trials on hidden versions count for public rounds and flags."""
    header = _header()
    group, trial, hidden, current = uuid4(), uuid4(), uuid4(), uuid4()
    header.run_group_ids = [group]
    header.task_ids = sorted([current, hidden])
    if case != "no_trials":
        header.page_trial_ids = [trial]
        if case != "ungraded":
            header.trial_ids = [trial]
            header.named_run_group_ids = [group]
    benchmark = SimpleNamespace(
        benchmark_id=BENCHMARK_ID,
        visibility="private" if case == "private" else "public",
        archived_at=header.computed_at if case == "archived" else None,
        deletion_started_at=header.computed_at if case == "deleting" else None,
    )
    session = AsyncMock()
    session.get.return_value = header
    trial_task = {"hidden_slot": current, "null_task": None}.get(case, hidden)
    session.scalars.return_value = [trial_task] if header.page_trial_ids else []
    monkeypatch.setattr(
        router_mod,
        "owned_detail",
        AsyncMock(return_value=SimpleNamespace(benchmark=benchmark)),
    )

    async def sees_tasks(_session, _principal, tasks):
        """The member sees the current slot but cannot open the older version."""
        return hidden not in tasks

    reads = AsyncMock(return_value=case not in {"inaccessible_trial", "missing_run"})
    monkeypatch.setattr(stored_leaderboard, "viewer_reads_all", reads)
    monkeypatch.setattr(
        stored_leaderboard,
        "viewer_sees_no_extra_run",
        AsyncMock(return_value=case != "extra_run"),
    )
    monkeypatch.setattr(stored_leaderboard, "viewer_sees_every_task", sees_tasks)
    stored, live = AsyncMock(return_value=_rounds()), AsyncMock(return_value=_rounds())
    monkeypatch.setattr(scores, "stored_rounds_page", stored)
    monkeypatch.setattr(router_mod, "custom_benchmark_rounds", live)
    caplog.set_level(logging.INFO, logger=stored_leaderboard.__name__)
    await router_mod.list_benchmark_rounds(
        BENCHMARK_ID,
        PRINCIPAL,
        session,
        Mock(max_page_size=500),
        group_id=group if case == "filtered" else None,
    )
    assert stored.await_count == int(hit)
    assert live.await_count == int(not hit)
    assert reads.await_args is not None
    assert list(reads.await_args.args[3]) == header.page_trial_ids
    assert reads.await_args.args[4] == [group, *header.named_run_group_ids]
    if hit:
        assert caplog.messages == []
        session.scalars.assert_awaited_once()
        lookup = session.scalars.await_args.args[0]
        assert list(lookup.compile().params.values()) == [[trial]]
        assert stored.await_args is not None
        held = stored.await_args.args[1]
        assert set(held.task_ids) == {current, hidden}
        assert held.page_trial_ids == (trial,)
    else:
        assert caplog.messages == [
            f"leaderboard_live_read kind=benchmark owner={BENCHMARK_ID} "
            "reason=rounds_viewer"
        ]
