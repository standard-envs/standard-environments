"""The rounds route logs why it builds live, not from its stored page (no DB)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from ge_api.db.tables import StoredBenchmarkRounds
from ge_api.routers import custom_benchmarks as router_mod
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
        AsyncMock(return_value=SimpleNamespace(benchmark=object())),
    )
    monkeypatch.setattr(
        router_mod, "viewer_may_read_stored_page", AsyncMock(return_value=covered)
    )
    monkeypatch.setattr(router_mod, "stored_rounds_page", stored_page)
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
            BENCHMARK_ID, PRINCIPAL, session, SimpleNamespace(max_page_size=100)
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
    monkeypatch.setattr(router_mod, "viewer_may_read_stored_page", authorize)
    monkeypatch.setattr(router_mod, "stored_rounds_page", stored)
    await router_mod.list_benchmark_rounds(
        BENCHMARK_ID, PRINCIPAL, session, SimpleNamespace(max_page_size=100)
    )
    held = stored.await_args.args[1]
    assert held.generation == 17 and held.computed_at == header.computed_at
    assert list(held.page_trial_ids) == [saved]
    assert list(held.task_ids) == [task]
