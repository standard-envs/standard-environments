"""Unit tests for stored public dataset leaderboard reads and header backfill."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import StoredDatasetRoundRow, StoredDatasetRounds
from ge_api.routers import datasets as datasets_router
from ge_api.schemas import DatasetRoundKey
from ge_api.services import analyze_stats, stored_dataset_rounds
from ge_api.services import dataset_leaderboard as live_service
from ge_core.ports.identity import Principal, Role

BUILT_AT = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
COMPLETED_AT = datetime(2026, 12, 1, 1, 30, tzinfo=UTC)
DIGEST_A = f"sha256:{'a' * 64}"
DIGEST_B = f"sha256:{'b' * 64}"
DIGEST_C = f"sha256:{'c' * 64}"
DIGEST_RAW = f"sha256:{'d' * 64}"


def _config(
    *, model: str = "gpt-5", load_settings: dict[str, Any] | None = None
) -> dict[str, Any]:
    """One minimal stored evaluation configuration payload."""
    doc: dict[str, Any] = {
        "model_provider": "openai",
        "model_name": model,
        "harness": "codex",
        "harness_version": "0.100.0",
        "reasoning_effort": "high",
        "agent_options": {},
        "environment": {"kind": "docker"},
    }
    if load_settings is not None:
        doc["model_load_settings"] = load_settings
    return doc


def _stored_row(
    dataset_id: UUID,
    *,
    digest: str = DIGEST_A,
    pool: str = "community",
    round_number: int = 1,
    complete: bool = True,
    score: float = 0.75,
    covered_tasks: int = 4,
    missing_ordinals: list[int] | None = None,
    config: dict[str, Any] | None = None,
) -> StoredDatasetRoundRow:
    """One stored round row in the exact shape `_replace_rows` writes."""
    return StoredDatasetRoundRow(
        dataset_id=dataset_id,
        config_digest=digest,
        round_pool=pool,
        round_number=round_number,
        complete=complete,
        score=score,
        completed_at=COMPLETED_AT,
        covered_tasks=covered_tasks,
        missing_ordinals=missing_ordinals,
        payload={
            "config": config or _config(),
            "judges": [
                {
                    "judge": {
                        "backend": "openai",
                        "model": "gpt-5",
                        "effort": "high",
                    },
                    "trial_count": covered_tasks,
                }
            ],
            "contributors": [
                {"user_id": "user-1", "attributed": True, "task_count": covered_tasks}
            ],
            "credential_sources": ["byo_api_key"],
            "cost_usd": 0.4,
            "cost_covered_tasks": covered_tasks,
            "runtime_seconds": 12.5,
            "runtime_covered_tasks": covered_tasks,
            "attempt_count": covered_tasks,
            "imported_task_count": 0,
            "older_version_task_count": 0,
        },
    )


def _header(
    dataset_id: UUID,
    *,
    stored_at: datetime | None = BUILT_AT,
    task_count: int | None = 4,
    task_ids: list[UUID] | None = None,
) -> StoredDatasetRounds:
    """One stored header row for *dataset_id*."""
    ids = [uuid4() for _ in range(task_count or 0)] if task_ids is None else task_ids
    return StoredDatasetRounds(
        dataset_id=dataset_id,
        board_id=uuid4(),
        computed_at=BUILT_AT,
        stored_at=stored_at,
        task_count=task_count,
        task_ids=ids,
        trial_ids=[],
    )


def _settings() -> Any:
    """Minimal API settings carrying `max_page_size`."""
    return SimpleNamespace(max_page_size=100)


class _ScriptedSession:
    """Minimal AsyncSession double answering get, scalar, scalars, and execute."""

    def __init__(
        self,
        *,
        header: StoredDatasetRounds | None,
        scalars: list[list[Any]] | None = None,
        scalar: list[Any] | None = None,
        executed: list[Any] | None = None,
    ) -> None:
        """Initialize scripted query results and statement recorder."""
        self._header = header
        self._scalars = list(scalars or [])
        self._scalar = list(scalar or [])
        self._executed = list(executed or [])
        self.executed_statements: list[Any] = []
        self.writes = 0

    async def get(self, model: Any, key: Any, **kwargs: Any) -> Any:
        """Return the scripted header when `StoredDatasetRounds` is fetched."""
        if model is StoredDatasetRounds:
            return self._header
        return None

    async def scalar(self, statement: Any) -> Any:
        """Return the next scripted scalar answer."""
        return self._scalar.pop(0)

    async def scalars(self, statement: Any) -> Any:
        """Return the next scripted scalars answer."""
        return self._scalars.pop(0)

    async def execute(self, statement: Any) -> Any:
        """Return the next scripted execute result and record writes and SQL."""
        self.executed_statements.append(statement)
        if (
            getattr(statement, "is_insert", False)
            or getattr(statement, "is_update", False)
            or getattr(statement, "is_delete", False)
        ):
            self.writes += 1
        return self._executed.pop(0)


def _result(rows: list[Any], *, mappings: bool = False) -> Any:
    """Wrap scripted rows in a SQLAlchemy-like Result double."""
    res = MagicMock()
    if mappings:
        res.mappings.return_value.all.return_value = rows
    else:
        res.all.return_value = rows
        res.tuples.return_value.all.return_value = rows
        res.first.return_value = rows[0] if rows else None
    return res


async def test_routes_never_call_live_dataset_leaderboard_for_built_or_unbuilt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both GET routes answer from stored rows or Building without scoring trials."""
    dataset_id = uuid4()
    round_id = uuid4()
    analysis_id = uuid4()
    header = _header(dataset_id)
    complete_row = _stored_row(dataset_id, complete=True, score=0.8, covered_tasks=4)
    incomplete_row = _stored_row(
        dataset_id,
        digest=DIGEST_B,
        complete=False,
        score=0.5,
        covered_tasks=2,
        missing_ordinals=[1, 3],
    )
    task_gap = {"task_id": uuid4(), "name": "task-1", "task_version": 1}

    async def boom(*args: Any, **kwargs: Any) -> Any:
        """Fail loudly if any live scoring path is invoked."""
        raise AssertionError("live dataset_leaderboard must not be called")

    monkeypatch.setattr(live_service, "dataset_leaderboard", boom)
    if hasattr(datasets_router, "dataset_leaderboard"):
        monkeypatch.setattr(datasets_router, "dataset_leaderboard", boom)
    monkeypatch.setattr(
        datasets_router, "publication_exists", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        stored_dataset_rounds, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(
        stored_dataset_rounds,
        "with_names",
        AsyncMock(
            side_effect=lambda _s, rounds: [
                {
                    **r,
                    "contributors": [
                        {**c, "display_name": "Alice"} for c in r["contributors"]
                    ],
                }
                for r in rounds
            ]
        ),
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )

    page_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        scalar=[1, 1],
        executed=[
            _result([(complete_row, round_id, analysis_id)]),
            _result([(incomplete_row, 4)]),
            _result([task_gap], mappings=True),
        ],
    )
    page = await datasets_router.get_dataset_leaderboard(
        principal=None,
        session=page_session,  # type: ignore[arg-type]
        settings=_settings(),
        dataset_id=dataset_id,
    )
    assert page.building is False
    assert page.total == 1
    assert len(page.items) == 1
    assert page.items[0].score == 0.8
    assert page.items[0].round_id == round_id
    assert page.items[0].latest_analysis_id == analysis_id
    assert page.items[0].contributors[0].name == "Alice"
    assert page.nearest_incomplete_round is not None
    assert page.nearest_incomplete_round.missing_tasks[0].name == "task-1"
    assert page.generated_at is None

    snapshot_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        scalar=[1],
        executed=[_result([(complete_row, round_id, analysis_id)])],
    )
    snapshot = await datasets_router.get_dataset_leaderboard_snapshot(
        principal=None,
        session=snapshot_session,  # type: ignore[arg-type]
        settings=_settings(),
        dataset_id=dataset_id,
    )
    assert snapshot.building is False
    assert snapshot.generated_at == BUILT_AT
    assert snapshot.total == 1
    assert len(snapshot.items) == 1
    assert snapshot.nearest_incomplete_round is None

    # Unbuilt header -> Building on both routes, read-only (zero writes).
    unbuilt_header = _header(dataset_id, stored_at=None, task_count=None, task_ids=[])
    for route_call in (
        lambda s: datasets_router.get_dataset_leaderboard(
            principal=None, session=s, settings=_settings(), dataset_id=dataset_id
        ),
        lambda s: datasets_router.get_dataset_leaderboard_snapshot(
            principal=None, session=s, settings=_settings(), dataset_id=dataset_id
        ),
    ):
        unbuilt_session = _ScriptedSession(header=unbuilt_header)
        response = await route_call(unbuilt_session)
        assert response.building is True
        assert response.items == []
        assert response.total == 0
        assert response.nearest_incomplete_round is None
        assert response.generated_at is None
        assert unbuilt_session.writes == 0


async def test_definition_mark_answers_building_and_held_score_sets_updating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A definition mark answers Building; a held score mark keeps rows updating."""
    dataset_id = uuid4()
    header = _header(dataset_id)
    complete_row = _stored_row(dataset_id, complete=True, score=0.9, covered_tasks=4)

    monkeypatch.setattr(
        stored_dataset_rounds, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(
        stored_dataset_rounds,
        "with_names",
        AsyncMock(
            side_effect=lambda _s, rounds: [
                {
                    **r,
                    "contributors": [
                        {**c, "display_name": "Alice"} for c in r["contributors"]
                    ],
                }
                for r in rounds
            ]
        ),
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )

    monkeypatch.setattr(
        stored_dataset_rounds,
        "marks_of",
        AsyncMock(return_value={header.board_id: ("d1", "definition")}),
    )
    rebuilding = await stored_dataset_rounds.stored_dataset_leaderboard(
        _ScriptedSession(header=header),  # type: ignore[arg-type]
        dataset_id,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=20,
        missing_offset=0,
    )
    assert rebuilding.building is True
    assert rebuilding.rows == []

    monkeypatch.setattr(
        stored_dataset_rounds,
        "marks_of",
        AsyncMock(return_value={header.board_id: ("s1", "score")}),
    )
    updating_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        scalar=[1],
        executed=[_result([(complete_row, None, None)])],
    )
    updating = await stored_dataset_rounds.stored_dataset_leaderboard(
        updating_session,  # type: ignore[arg-type]
        dataset_id,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=20,
        missing_offset=0,
        section="completed",
    )
    assert updating.building is False
    assert updating.scores_updating is True
    assert len(updating.rows) == 1


async def test_every_reader_gets_identical_stored_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Visitor and two different signed-in readers receive the exact same payload."""
    dataset_id = uuid4()
    header = _header(dataset_id)
    complete_row = _stored_row(dataset_id, complete=True, score=0.75, covered_tasks=4)
    incomplete_row = _stored_row(
        dataset_id,
        digest=DIGEST_C,
        complete=False,
        score=0.5,
        covered_tasks=2,
        missing_ordinals=[0, 2],
    )
    gaps = [
        {"task_id": uuid4(), "name": "t0", "task_version": 1},
        {"task_id": uuid4(), "name": "t2", "task_version": 2},
    ]
    monkeypatch.setattr(
        datasets_router, "publication_exists", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        stored_dataset_rounds, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(
        stored_dataset_rounds,
        "with_names",
        AsyncMock(
            side_effect=lambda _s, rounds: [
                {
                    **r,
                    "contributors": [
                        {**c, "display_name": "Alice"} for c in r["contributors"]
                    ],
                }
                for r in rounds
            ]
        ),
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )

    viewers: list[Principal | None] = [
        None,
        Principal(user_id="reader-a", role=Role.CONTRIBUTOR),
        Principal(user_id="reader-b", role=Role.ADMIN),
    ]
    bodies = []
    for viewer in viewers:
        s = _ScriptedSession(
            header=header,
            scalars=[header.task_ids],
            scalar=[1, 1],
            executed=[
                _result([(complete_row, None, None)]),
                _result([(incomplete_row, 4)]),
                _result(gaps, mappings=True),
            ],
        )
        resp = await datasets_router.get_dataset_leaderboard(
            principal=viewer,
            session=s,  # type: ignore[arg-type]
            settings=_settings(),
            dataset_id=dataset_id,
        )
        bodies.append(resp.model_dump(mode="json"))

    assert bodies[0] == bodies[1] == bodies[2]


async def test_held_round_resolves_against_stored_rows_without_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held round key (even with rewritten load-settings digest) resolves from
    `stored_dataset_round_rows` at its current position."""
    dataset_id = uuid4()
    header = _header(dataset_id)
    cfg = _config(load_settings={"quantization": "fp8"})
    held_row = _stored_row(
        dataset_id,
        digest=DIGEST_RAW,
        complete=False,
        score=0.5,
        covered_tasks=2,
        missing_ordinals=[1, 3],
        config=cfg,
    )
    published_digest = live_service.progress_configuration(
        cfg, DIGEST_RAW, [], [], levels=()
    ).digest
    assert published_digest != DIGEST_RAW

    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        stored_dataset_rounds, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(
        stored_dataset_rounds,
        "with_names",
        AsyncMock(
            side_effect=lambda _s, rounds: [
                {
                    **r,
                    "contributors": [
                        {**c, "display_name": "Alice"} for c in r["contributors"]
                    ],
                }
                for r in rounds
            ]
        ),
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )

    session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        scalar=[2],
        executed=[
            _result([(DIGEST_RAW, cfg)]),
            _result([(held_row, 1, 4)]),
            _result(
                [{"task_id": uuid4(), "name": "t1", "task_version": 1}], mappings=True
            ),
        ],
    )
    board = await stored_dataset_rounds.stored_dataset_leaderboard(
        session,  # type: ignore[arg-type]
        dataset_id,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=1,
        missing_offset=0,
        section="progress",
        held_round=DatasetRoundKey(
            config_digest=published_digest, round_pool="community", round_number=1
        ),
    )
    assert board.building is False
    assert board.incomplete_round_offset == 1
    assert board.nearest_incomplete_round is not None
    assert board.nearest_incomplete_round.round_key is not None
    assert board.nearest_incomplete_round.round_key.config_digest == published_digest


async def test_backfill_dataset_headers_marks_unbuilt_and_retries_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start-pass backfill marks unbuilt unmarked headers once, asks their builds,
    and retries beside on failure without marking already-marked headers twice."""
    ds_one, board_one = uuid4(), uuid4()
    ds_two, board_two = uuid4(), uuid4()

    class _FakeBegin:
        """No-op async transaction context manager for mocked backfill tests."""

        async def __aenter__(self) -> None:
            """Enter the no-op transaction."""
            return None

        async def __aexit__(self, *exc: Any) -> None:
            """Exit the no-op transaction."""
            return None

    class _FakeSession:
        """Minimal session double yielding scripted unbuilt header rows."""

        def __init__(self, rows: list[tuple[UUID, UUID]]) -> None:
            """Store the rows returned by `execute`."""
            self._rows = rows

        def begin(self) -> _FakeBegin:
            """Return a no-op transaction context manager."""
            return _FakeBegin()

        async def execute(self, statement: Any) -> Any:
            """Return the scripted unbuilt headers result."""
            return _result(self._rows)

    runs = [
        _FakeSession([(ds_one, board_one), (ds_two, board_two)]),
        _FakeSession([]),
    ]

    @asynccontextmanager
    async def session_factory() -> Any:
        """Yield the next fake session in sequence."""
        yield runs.pop(0)

    created = AsyncMock(side_effect=[2, 0])
    marked = AsyncMock()
    requested = MagicMock()
    retried = MagicMock()
    monkeypatch.setattr(analyze_stats, "create_dataset_headers", created)
    monkeypatch.setattr(analyze_stats, "mark_boards", marked)
    monkeypatch.setattr(analyze_stats, "request_rebuilds", requested)
    monkeypatch.setattr(analyze_stats, "retry_beside", retried)

    first = await analyze_stats.backfill_dataset_headers(session_factory)  # type: ignore[arg-type]
    assert first == 2
    marked.assert_awaited_once()
    assert marked.await_args is not None
    assert set(marked.await_args.args[1]) == {board_one, board_two}
    requested.assert_called_once()
    assert requested.call_args is not None
    assert set(requested.call_args.args[1]) == {
        ("dataset", ds_one),
        ("dataset", ds_two),
    }

    # Second start finds nothing unbuilt & unmarked -> marks and asks nothing.
    second = await analyze_stats.backfill_dataset_headers(session_factory)  # type: ignore[arg-type]
    assert second == 0
    assert marked.await_count == 1
    assert requested.call_count == 1

    # Failure schedules retry_beside and returns 0.
    @asynccontextmanager
    async def broken_factory() -> Any:
        """Raise a simulated database error before yielding."""
        raise RuntimeError("db down")
        yield  # pragma: no cover

    failed = await analyze_stats.backfill_dataset_headers(broken_factory)  # type: ignore[arg-type]
    assert failed == 0
    retried.assert_called_once()


async def test_empty_built_dataset_and_unpublished_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty built dataset returns empty; an unpublished one returns 404."""
    from fastapi import HTTPException

    dataset_id = uuid4()
    empty_header = _header(dataset_id, stored_at=BUILT_AT, task_count=0, task_ids=[])
    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        datasets_router, "publication_exists", AsyncMock(return_value=True)
    )
    page = await datasets_router.get_dataset_leaderboard_snapshot(
        principal=None,
        session=_ScriptedSession(header=empty_header),  # type: ignore[arg-type]
        settings=_settings(),
        dataset_id=dataset_id,
    )
    assert page.building is False
    assert page.task_count == 0
    assert page.items == []
    assert page.generated_at == BUILT_AT

    monkeypatch.setattr(
        datasets_router, "publication_exists", AsyncMock(return_value=False)
    )
    with pytest.raises(HTTPException) as exc:
        await datasets_router.get_dataset_leaderboard(
            principal=None,
            session=_ScriptedSession(header=None),  # type: ignore[arg-type]
            settings=_settings(),
            dataset_id=dataset_id,
        )
    assert exc.value.status_code == 404


async def test_missing_header_data_mark_public_gaps_held_fallback_and_torn_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover absent header, DATA mark, public gap filter, held fallback, and torn
    header task_count during a concurrent publish rebuild."""
    from sqlalchemy.dialects import postgresql

    dataset_id = uuid4()
    # 1. Absent header -> Building, read-only.
    absent_session = _ScriptedSession(header=None)
    absent = await stored_dataset_rounds.stored_dataset_leaderboard(
        absent_session,  # type: ignore[arg-type]
        dataset_id,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=20,
        missing_offset=0,
    )
    assert absent.building is True and absent_session.writes == 0

    # 2. DATA mark serves stored rows with scores_updating=True.
    header = _header(dataset_id, task_count=4)
    complete_row = _stored_row(dataset_id, complete=True, score=0.7, covered_tasks=4)
    monkeypatch.setattr(
        stored_dataset_rounds,
        "marks_of",
        AsyncMock(return_value={header.board_id: ("m1", "data")}),
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(
        stored_dataset_rounds,
        "with_names",
        AsyncMock(
            side_effect=lambda _s, rounds: [
                {
                    **r,
                    "contributors": [
                        {**c, "display_name": "Alice"} for c in r["contributors"]
                    ],
                }
                for r in rounds
            ]
        ),
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )
    data_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        scalar=[1],
        executed=[_result([(complete_row, None, None)])],
    )
    data_board = await stored_dataset_rounds.stored_dataset_leaderboard(
        data_session,  # type: ignore[arg-type]
        dataset_id,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=20,
        missing_offset=0,
        section="completed",
    )
    assert data_board.building is False and data_board.scores_updating is True

    # 3. Held round miss falls back to offset; torn header task_count (4) vs newer
    # snapshot task_count (6) with covered_tasks=4 still builds valid progress (>= 1),
    # and the gaps SQL enforces public_task_clause().
    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    fallback_row = _stored_row(
        dataset_id,
        digest=DIGEST_B,
        complete=False,
        score=0.5,
        covered_tasks=4,
        missing_ordinals=[4, 5],
    )
    torn_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        scalar=[1],
        executed=[
            _result([]),  # held_round candidate lookup misses -> falls back to offset
            _result([(fallback_row, 6)]),  # snapshot task_count grew 4 -> 6
            _result(
                [{"task_id": uuid4(), "name": "t4", "task_version": 1}], mappings=True
            ),
        ],
    )
    torn_board = await stored_dataset_rounds.stored_dataset_leaderboard(
        torn_session,  # type: ignore[arg-type]
        dataset_id,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=20,
        missing_offset=0,
        section="progress",
        held_round=DatasetRoundKey(
            config_digest=DIGEST_A, round_pool="community", round_number=1
        ),
    )
    assert torn_board.nearest_incomplete_round is not None
    assert torn_board.nearest_incomplete_round.missing_task_total == 2
    assert torn_board.nearest_incomplete_round.task_count == 6
    gaps_sql = str(
        torn_session.executed_statements[-1].compile(dialect=postgresql.dialect())
    )
    assert "tasks.visibility" in gaps_sql and "tasks.state" in gaps_sql
