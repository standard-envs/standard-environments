"""Unit tests for stored public dataset leaderboard reads and header backfill."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import StoredDatasetRoundRow, StoredDatasetRounds
from ge_api.routers import datasets as datasets_router
from ge_api.schemas import DatasetRoundKey
from ge_api.services import analyze_stats, stored_dataset_rounds
from ge_api.services import dataset_leaderboard as live_service
from ge_core.ports.identity import Principal, Role

BUILT_AT = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
REBUILT_AT = datetime(2026, 12, 1, 2, 5, tzinfo=UTC)
COMPLETED_AT = datetime(2026, 12, 1, 1, 30, tzinfo=UTC)
DIGEST_A = f"sha256:{'a' * 64}"
DIGEST_B = f"sha256:{'b' * 64}"
DIGEST_C = f"sha256:{'c' * 64}"
DIGEST_RAW = f"sha256:{'d' * 64}"
SETTINGS: Any = SimpleNamespace(max_page_size=100)


def _config(*, load_settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build one minimal stored evaluation configuration payload."""
    doc: dict[str, Any] = {
        "model_provider": "openai",
        "model_name": "gpt-5",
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
    complete: bool = True,
    score: float = 0.75,
    covered_tasks: int = 4,
    missing_ordinals: list[int] | None = None,
    config: dict[str, Any] | None = None,
) -> StoredDatasetRoundRow:
    """Build one stored round row in the exact shape `_replace_rows` writes."""
    return StoredDatasetRoundRow(
        dataset_id=dataset_id,
        config_digest=digest,
        round_pool="community",
        round_number=1,
        complete=complete,
        score=score,
        completed_at=COMPLETED_AT,
        covered_tasks=covered_tasks,
        missing_ordinals=missing_ordinals,
        payload={
            "config": config or _config(),
            "judges": [
                {
                    "judge": {"backend": "openai", "model": "gpt-5", "effort": "high"},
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
    published: bool = True,
) -> StoredDatasetRounds:
    """Build one stored header row for *dataset_id*."""
    return StoredDatasetRounds(
        dataset_id=dataset_id,
        board_id=uuid4(),
        computed_at=BUILT_AT,
        stored_at=stored_at,
        task_count=task_count,
        task_ids=[uuid4() for _ in range(task_count or 0)],
        trial_ids=[],
        published=published,
    )


_ROW_FIELDS = (
    "config_digest",
    "round_pool",
    "round_number",
    "score",
    "completed_at",
    "covered_tasks",
    "payload",
)


def _row_fields(row: StoredDatasetRoundRow | None, prefix: str = "") -> dict[str, Any]:
    """Project stored-round columns with *prefix* (or Nones when *row* is absent)."""
    return {
        f"{prefix}{field}": (getattr(row, field) if row is not None else None)
        for field in _ROW_FIELDS
    }


def _snapshot_rows(
    *,
    stored_at: datetime | None = BUILT_AT,
    task_count: int | None = 4,
    published: bool = True,
    revoked: bool = False,
    total: int | None = None,
    progress_total: int | None = None,
    ranked: list[tuple[StoredDatasetRoundRow, UUID | None, UUID | None]] | None = None,
    nearest: StoredDatasetRoundRow | None = None,
    nearest_position: int | None = None,
    missing_tasks: list[dict[str, Any]] | None = None,
    missing_total: int | None = None,
    has_hidden_member: bool | None = None,
    has_queued_scores: bool | None = None,
    has_board_mark: bool | None = None,
) -> Any:
    """Build the single-statement mappings result for `stored_dataset_leaderboard`."""
    entries = ranked or []
    resolved_missing = (
        missing_total
        if missing_total is not None
        else (max(0, (task_count or 0) - nearest.covered_tasks) if nearest else 0)
    )
    base: dict[str, Any] = {
        "stored_at": stored_at,
        "task_count": task_count,
        "published": published,
        "dependencies_revoked": revoked,
        "total": total if total is not None else len(entries),
        "progress_total": (
            progress_total if progress_total is not None else (1 if nearest else 0)
        ),
        **_row_fields(nearest, "progress_"),
        "nearest_position": (
            nearest_position
            if nearest_position is not None
            else (0 if nearest else None)
        ),
        "progress_missing_tasks": (missing_tasks or []) if nearest else None,
        "progress_missing_total": resolved_missing if nearest else 0,
    }
    if has_hidden_member is not None:
        base["has_hidden_member"] = has_hidden_member
    if has_queued_scores is not None:
        base["has_queued_scores"] = has_queued_scores
    if has_board_mark is not None:
        base["has_board_mark"] = has_board_mark
    rows = [
        {**base, **_row_fields(row), "round_id": rid, "latest_analysis_id": aid}
        for row, rid, aid in entries
    ] or [{**base, **_row_fields(None), "round_id": None, "latest_analysis_id": None}]
    return _result(rows, mappings=True)


def _result(rows: list[Any], *, mappings: bool = False) -> Any:
    """Wrap scripted rows in a SQLAlchemy-like Result double."""
    res = MagicMock()
    if mappings:
        res.mappings.return_value.all.return_value = rows
    else:
        res.all.return_value = rows
        res.tuples.return_value.all.return_value = rows
    return res


class _ScriptedSession:
    """Minimal AsyncSession double answering get, scalars, and execute."""

    def __init__(
        self,
        *,
        header: StoredDatasetRounds | None,
        scalars: list[list[Any]] | None = None,
        executed: list[Any] | None = None,
    ) -> None:
        """Initialize scripted query answers and statement recording."""
        self._header = header
        self._scalars = list(scalars or [])
        self._executed = list(executed or [])
        self.executed_statements: list[Any] = []
        self.writes = 0

    async def get(self, model: Any, key: Any, **kwargs: Any) -> Any:
        """Return the scripted header when `StoredDatasetRounds` is fetched."""
        return self._header if model is StoredDatasetRounds else None

    async def scalars(self, statement: Any) -> Any:
        """Return the next scripted scalars answer."""
        return self._scalars.pop(0)

    async def execute(self, statement: Any) -> Any:
        """Return the next scripted execute result and count writes."""
        self.executed_statements.append(statement)
        if any(
            getattr(statement, flag, False)
            for flag in ("is_insert", "is_update", "is_delete")
        ):
            self.writes += 1
        return self._executed.pop(0)

    async def scalar(self, _statement: Any) -> Any:
        """Return no stored workflow facets for scripted reads."""
        return None


async def _read(
    session: _ScriptedSession, dataset_id: UUID, **kwargs: Any
) -> live_service.DatasetLeaderboard:
    """Invoke `stored_dataset_leaderboard` with standard paging defaults."""
    defaults: dict[str, Any] = {
        "limit": 20,
        "offset": 0,
        "incomplete_offset": 0,
        "missing_limit": 20,
        "missing_offset": 0,
    }
    defaults.update(kwargs)
    return await stored_dataset_rounds.stored_dataset_leaderboard(
        session,  # type: ignore[arg-type]
        dataset_id,
        **defaults,
    )


def _wire_stored_read(
    monkeypatch: pytest.MonkeyPatch,
    *,
    marks: dict[UUID, tuple[str, str]] | None = None,
    published: bool = True,
) -> None:
    """Patch read-side lookups (names, efforts, marks, score state, publication)."""
    monkeypatch.setattr(
        datasets_router, "publication_exists", AsyncMock(return_value=published)
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "marks_of", AsyncMock(return_value=marks or {})
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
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


async def test_routes_never_call_live_dataset_leaderboard_for_built_or_unbuilt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both GET routes answer from stored rows or Building without scoring trials."""
    dataset_id, round_id, analysis_id = uuid4(), uuid4(), uuid4()
    header = _header(dataset_id)
    complete_row = _stored_row(dataset_id, score=0.8)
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
    _wire_stored_read(monkeypatch)

    page = await datasets_router.get_dataset_leaderboard(
        principal=None,
        session=_ScriptedSession(
            header=header,
            scalars=[header.task_ids],
            executed=[
                _snapshot_rows(
                    ranked=[(complete_row, round_id, analysis_id)],
                    nearest=incomplete_row,
                    missing_tasks=[task_gap],
                )
            ],
        ),  # type: ignore[arg-type]
        settings=SETTINGS,
        dataset_id=dataset_id,
    )
    assert (page.building, page.total, page.generated_at) == (False, 1, None)
    assert (page.items[0].score, page.items[0].round_id) == (0.8, round_id)
    assert page.items[0].latest_analysis_id == analysis_id
    assert page.items[0].contributors[0].name == "Alice"
    assert page.nearest_incomplete_round is not None
    assert page.nearest_incomplete_round.missing_tasks[0].name == "task-1"

    snapshot = await datasets_router.get_dataset_leaderboard_snapshot(
        principal=None,
        session=_ScriptedSession(
            header=header,
            scalars=[header.task_ids],
            executed=[_snapshot_rows(ranked=[(complete_row, round_id, analysis_id)])],
        ),  # type: ignore[arg-type]
        settings=SETTINGS,
        dataset_id=dataset_id,
    )
    assert (snapshot.building, snapshot.generated_at, snapshot.total) == (
        False,
        BUILT_AT,
        1,
    )
    assert snapshot.nearest_incomplete_round is None

    unbuilt = _header(dataset_id, stored_at=None, task_count=None)
    for route_call in (
        datasets_router.get_dataset_leaderboard,
        datasets_router.get_dataset_leaderboard_snapshot,
    ):
        session = _ScriptedSession(header=unbuilt)
        resp = await route_call(
            principal=None,
            session=session,  # type: ignore[arg-type]
            settings=SETTINGS,
            dataset_id=dataset_id,
        )
        assert (resp.building, resp.items, resp.total, resp.generated_at) == (
            True,
            [],
            0,
            None,
        )
        assert resp.nearest_incomplete_round is None and session.writes == 0


async def test_definition_mark_answers_building_and_held_score_sets_updating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A definition mark answers Building; a held score mark keeps rows updating."""
    dataset_id = uuid4()
    header = _header(dataset_id)
    _wire_stored_read(monkeypatch, marks={header.board_id: ("d1", "definition")})

    rebuilding = await _read(_ScriptedSession(header=header), dataset_id)
    assert rebuilding.building is True and rebuilding.rows == []

    _wire_stored_read(monkeypatch, marks={header.board_id: ("s1", "score")})
    updating = await _read(
        _ScriptedSession(
            header=header,
            scalars=[header.task_ids],
            executed=[
                _snapshot_rows(
                    ranked=[(_stored_row(dataset_id, score=0.9), None, None)]
                )
            ],
        ),
        dataset_id,
        section="completed",
    )
    assert (updating.building, updating.scores_updating, len(updating.rows)) == (
        False,
        True,
        1,
    )


async def test_every_reader_gets_identical_stored_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Visitor and two different signed-in readers receive the exact same payload."""
    dataset_id = uuid4()
    header = _header(dataset_id)
    complete_row = _stored_row(dataset_id)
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
    _wire_stored_read(monkeypatch)
    viewers: list[Principal | None] = [
        None,
        Principal(user_id="reader-a", role=Role.CONTRIBUTOR),
        Principal(user_id="reader-b", role=Role.ADMIN),
    ]
    bodies = [
        (
            await datasets_router.get_dataset_leaderboard(
                principal=viewer,
                session=_ScriptedSession(
                    header=header,
                    scalars=[header.task_ids],
                    executed=[
                        _snapshot_rows(
                            ranked=[(complete_row, None, None)],
                            nearest=incomplete_row,
                            missing_tasks=gaps,
                        )
                    ],
                ),  # type: ignore[arg-type]
                settings=SETTINGS,
                dataset_id=dataset_id,
            )
        ).model_dump(mode="json")
        for viewer in viewers
    ]
    assert bodies[0] == bodies[1] == bodies[2]


async def test_held_round_resolves_against_stored_rows_without_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held round key (even with load-settings digest) resolves on stored rows."""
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
    _wire_stored_read(monkeypatch)

    board = await _read(
        _ScriptedSession(
            header=header,
            scalars=[header.task_ids],
            executed=[
                _result([(DIGEST_RAW, cfg)]),
                _snapshot_rows(
                    total=0,
                    progress_total=2,
                    nearest=held_row,
                    nearest_position=1,
                    missing_tasks=[
                        {"task_id": uuid4(), "name": "t1", "task_version": 1}
                    ],
                ),
            ],
        ),
        dataset_id,
        missing_limit=1,
        section="progress",
        held_round=DatasetRoundKey(
            config_digest=published_digest, round_pool="community", round_number=1
        ),
    )
    assert (board.building, board.incomplete_round_offset) == (False, 1)
    assert board.nearest_incomplete_round is not None
    assert board.nearest_incomplete_round.round_key is not None
    assert board.nearest_incomplete_round.round_key.config_digest == published_digest


async def test_backfill_dataset_headers_marks_unbuilt_and_retries_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start-pass backfill marks unbuilt unmarked headers once, asks their builds,
    and retries beside on failure without marking already-marked headers twice."""
    ds_one, board_one, ds_two, board_two = uuid4(), uuid4(), uuid4(), uuid4()
    batches = [[(ds_one, board_one), (ds_two, board_two)], []]
    seen_sql: list[str] = []
    steps: list[str] = []

    @asynccontextmanager
    async def session_factory() -> Any:
        """Yield a mocked session returning the next unbuilt header batch."""
        session = MagicMock()
        session.begin.return_value.__aenter__ = AsyncMock(return_value=None)
        session.begin.return_value.__aexit__ = AsyncMock(return_value=None)

        async def _exec(stmt: Any) -> Any:
            """Record compiled backfill SQL and return the scripted header batch."""
            seen_sql.append(str(stmt.compile(dialect=postgresql.dialect())))
            return _result(batches.pop(0))

        session.execute = AsyncMock(side_effect=_exec)
        yield session
        steps.append("closed")

    marked, requested, retried = AsyncMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(
        analyze_stats, "create_dataset_headers", AsyncMock(side_effect=[2, 0])
    )
    monkeypatch.setattr(analyze_stats, "mark_boards", marked)
    monkeypatch.setattr(analyze_stats, "request_rebuilds", requested)
    monkeypatch.setattr(analyze_stats, "retry_beside", retried)
    monkeypatch.setattr(
        analyze_stats,
        "refresh_task_modes",
        AsyncMock(side_effect=lambda *_: steps.append("modes")),
    )

    assert await analyze_stats.backfill_dataset_headers(session_factory) == 2  # type: ignore[arg-type]
    # The marking session ends before any header is held for its modes (ADR-0053).
    assert steps == ["closed", "modes", "closed"]
    assert "analyze_board_parts.part" in seen_sql[0]
    assert "held" not in seen_sql[0]
    assert marked.await_args is not None and requested.call_args is not None
    assert set(marked.await_args.args[1]) == {board_one, board_two}
    assert set(requested.call_args.args[1]) == {
        ("dataset", ds_one),
        ("dataset", ds_two),
    }

    assert await analyze_stats.backfill_dataset_headers(session_factory) == 0  # type: ignore[arg-type]
    assert (marked.await_count, requested.call_count) == (1, 1)

    @asynccontextmanager
    async def broken_factory() -> Any:
        """Raise a simulated database error before yielding."""
        raise RuntimeError("db down")
        yield  # pragma: no cover

    assert await analyze_stats.backfill_dataset_headers(broken_factory) == 0  # type: ignore[arg-type]
    retried.assert_called_once()


async def test_empty_built_dataset_and_unpublished_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty built dataset returns empty; an unpublished one returns 404."""
    dataset_id = uuid4()
    _wire_stored_read(monkeypatch)
    page = await datasets_router.get_dataset_leaderboard_snapshot(
        principal=None,
        session=_ScriptedSession(header=_header(dataset_id, task_count=0)),  # type: ignore[arg-type]
        settings=SETTINGS,
        dataset_id=dataset_id,
    )
    assert (page.building, page.task_count, page.items, page.generated_at) == (
        False,
        0,
        [],
        BUILT_AT,
    )

    _wire_stored_read(monkeypatch, published=False)
    with pytest.raises(HTTPException) as exc:
        await datasets_router.get_dataset_leaderboard(
            principal=None,
            session=_ScriptedSession(header=None),  # type: ignore[arg-type]
            settings=SETTINGS,
            dataset_id=dataset_id,
        )
    assert exc.value.status_code == 404


async def test_missing_header_data_mark_single_snapshot_and_public_gap_paging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover absent header, DATA mark, single-statement snapshot consistency for
    completed/progress counts, and SQL-filtered public missing-task paging."""
    dataset_id = uuid4()
    absent_session = _ScriptedSession(header=None)
    absent = await _read(absent_session, dataset_id)
    assert absent.building is True and absent_session.writes == 0

    header = _header(dataset_id, task_count=4)
    _wire_stored_read(monkeypatch, marks={header.board_id: ("m1", "data")})
    completed_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        executed=[
            _snapshot_rows(
                stored_at=REBUILT_AT,
                task_count=6,
                total=1,
                ranked=[
                    (_stored_row(dataset_id, score=0.7, covered_tasks=6), None, None)
                ],
            )
        ],
    )
    data_board = await _read(completed_session, dataset_id, section="completed")
    assert (data_board.building, data_board.scores_updating) == (False, True)
    assert (data_board.stored_at, data_board.task_count, data_board.total) == (
        REBUILT_AT,
        6,
        1,
    )
    assert data_board.rows[0].task_count == 6
    assert len(completed_session.executed_statements) == 1

    _wire_stored_read(monkeypatch)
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
        executed=[
            _result([]),
            _snapshot_rows(
                stored_at=REBUILT_AT,
                task_count=6,
                total=0,
                progress_total=1,
                nearest=fallback_row,
                missing_tasks=[{"task_id": uuid4(), "name": "t4", "task_version": 1}],
                missing_total=1,
            ),
        ],
    )
    torn_board = await _read(
        torn_session,
        dataset_id,
        missing_limit=1,
        section="progress",
        held_round=DatasetRoundKey(
            config_digest=DIGEST_A, round_pool="community", round_number=1
        ),
    )
    assert torn_board.nearest_incomplete_round is not None
    assert (
        torn_board.nearest_incomplete_round.missing_task_total,
        torn_board.nearest_incomplete_round.task_count,
    ) == (1, 6)
    snapshot_sql = str(
        torn_session.executed_statements[-1].compile(dialect=postgresql.dialect())
    )
    assert "tasks.visibility" in snapshot_sql and "tasks.state" in snapshot_sql
    assert "stored_dataset_rounds.trial_ids" in snapshot_sql
    assert "purged_at" in snapshot_sql and "owner_only" in snapshot_sql
    assert "trial_outcomes.root_trial_id" in snapshot_sql
    # Both incomplete count and nearest CTE filter out rounds with no public gaps.
    nearest_cte = snapshot_sql[
        snapshot_sql.index("nearest_stored_incomplete") : snapshot_sql.index(
            "stored_round_page"
        )
    ]
    assert "EXISTS" in nearest_cte and "missing_ordinals" in nearest_cte
    progress_total_sql = snapshot_sql[
        snapshot_sql.index("AS total") : snapshot_sql.index("AS progress_total")
    ]
    assert "EXISTS" in progress_total_sql and "missing_ordinals" in progress_total_sql
    window_end = snapshot_sql.index("AS stored_missing_task_window")
    window_clause = snapshot_sql[
        snapshot_sql.rindex("tasks.visibility", 0, window_end) : window_end
    ]
    assert "LIMIT" in window_clause and "OFFSET" in window_clause

    revoked_board = await _read(
        _ScriptedSession(
            header=header,
            scalars=[header.task_ids],
            executed=[
                _snapshot_rows(
                    revoked=True,
                    task_count=6,
                    total=1,
                    ranked=[(_stored_row(dataset_id, score=0.9), None, None)],
                )
            ],
        ),
        dataset_id,
    )
    assert (revoked_board.building, revoked_board.rows, revoked_board.total) == (
        True,
        [],
        0,
    )


@pytest.mark.parametrize(
    "flag",
    ["has_hidden_member", "has_queued_scores", "has_board_mark"],
)
async def test_stored_dataset_leaderboard_settled_public_guard_runs_in_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    flag: str,
) -> None:
    """The completion-only snapshot flag checks hidden members, queued direct/fork
    scores, and board marks in one snapshot without logging `leaderboard_building`."""
    import logging

    _wire_stored_read(monkeypatch)
    caplog.set_level(logging.INFO, logger=stored_dataset_rounds.__name__)
    dataset_id = uuid4()
    header = _header(dataset_id, task_count=4)
    incomplete = _stored_row(
        dataset_id,
        digest=DIGEST_A,
        complete=False,
        score=0.5,
        covered_tasks=2,
        missing_ordinals=[2, 3],
    )
    missing = [
        {"task_id": uuid4(), "name": "t2", "task_version": 1},
        {"task_id": uuid4(), "name": "t3", "task_version": 1},
    ]

    # Even when pre-snapshot marks_of={} and scores_state=(False, False) (drain raced
    # before snapshot), any True snapshot guard returns building without logging.
    guarded_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        executed=[
            _snapshot_rows(
                task_count=4,
                total=0,
                progress_total=1,
                nearest=incomplete,
                missing_tasks=missing,
                missing_total=2,
                has_hidden_member=flag == "has_hidden_member",
                has_queued_scores=flag == "has_queued_scores",
                has_board_mark=flag == "has_board_mark",
            )
        ],
    )
    guarded_board = await _read(
        guarded_session,
        dataset_id,
        section="progress",
        require_settled_public=True,
    )
    assert guarded_board.building is True
    assert guarded_board.nearest_incomplete_round is None
    assert caplog.messages == []
    guarded_sql = str(
        guarded_session.executed_statements[-1].compile(dialect=postgresql.dialect())
    )
    assert "AS has_hidden_member" in guarded_sql
    assert "LEFT OUTER JOIN tasks" in guarded_sql
    assert "tasks.task_id IS NULL" in guarded_sql
    assert "AS has_queued_scores" in guarded_sql
    assert "score_refresh_queue" in guarded_sql
    assert "task_run_returns" in guarded_sql
    assert "AS has_board_mark" in guarded_sql
    assert "analyze_board_parts" in guarded_sql

    clear_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        executed=[
            _snapshot_rows(
                task_count=4,
                total=0,
                progress_total=1,
                nearest=incomplete,
                missing_tasks=missing,
                missing_total=2,
                has_hidden_member=False,
                has_queued_scores=False,
                has_board_mark=False,
            )
        ],
    )
    clear_board = await _read(
        clear_session,
        dataset_id,
        section="progress",
        require_settled_public=True,
    )
    assert clear_board.building is False
    assert clear_board.nearest_incomplete_round is not None
    assert len(clear_board.nearest_incomplete_round.missing_tasks) == 2

    default_session = _ScriptedSession(
        header=header,
        scalars=[header.task_ids],
        executed=[
            _snapshot_rows(
                task_count=4,
                total=0,
                progress_total=1,
                nearest=incomplete,
                missing_tasks=missing,
                missing_total=2,
            )
        ],
    )
    default_board = await _read(default_session, dataset_id, section="progress")
    assert default_board.building is False
    default_sql = str(
        default_session.executed_statements[-1].compile(dialect=postgresql.dialect())
    )
    assert "AS has_hidden_member" not in default_sql
    assert "AS has_queued_scores" not in default_sql
    assert "AS has_board_mark" not in default_sql


async def test_stored_dataset_leaderboard_published_and_parity_guard(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unpublished header returns building=True early without snapshot SQL; a
    published header whose `dependencies_revoked` disagrees logs WARNING and hides."""
    import logging

    _wire_stored_read(monkeypatch)
    caplog.set_level(logging.INFO, logger=stored_dataset_rounds.__name__)
    dataset_id = uuid4()

    # Early exit when header.published is False (no snapshot query executed).
    withdrawn_session = _ScriptedSession(header=_header(dataset_id, published=False))
    withdrawn_board = await _read(withdrawn_session, dataset_id)
    assert (withdrawn_board.building, withdrawn_board.rows, withdrawn_board.total) == (
        True,
        [],
        0,
    )
    assert withdrawn_session.executed_statements == []
    assert any("reason=revoked" in m for m in caplog.messages)

    # Defense-in-depth: header.published=True but snapshot dependencies_revoked=True
    # logs a WARNING parity mismatch and still answers building=True.
    caplog.clear()
    mismatch_session = _ScriptedSession(
        header=_header(dataset_id, published=True),
        scalars=[[uuid4()]],
        executed=[_snapshot_rows(published=True, revoked=True)],
    )
    mismatch_board = await _read(mismatch_session, dataset_id)
    assert mismatch_board.building is True
    assert any(
        r.levelno == logging.WARNING and "published_parity_mismatch" in r.message
        for r in caplog.records
    )
    snapshot_sql = str(
        mismatch_session.executed_statements[-1].compile(dialect=postgresql.dialect())
    )
    assert "trials.job_id IS NOT NULL" in snapshot_sql


async def test_round_facets_follow_the_authorized_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The offset page includes other rounds' facets until the snapshot is revoked."""
    _wire_stored_read(monkeypatch)
    dataset = uuid4()
    header = _header(dataset)
    for revoked in (False, True):
        snapshot = _snapshot_rows(total=3, revoked=revoked)
        snapshot.mappings().all()[0]["workflows"] = {
            "modes": ["team"],
            "roles": ["lead"],
            "steps": [],
            "label_keys": ["rung"],
            "counts": {"single": 0, "team": 3, "unresolved": 0},
        }
        session = _ScriptedSession(
            header=header, scalars=[header.task_ids], executed=[snapshot]
        )
        board = await _read(session, dataset, offset=3)
        assert board.rows == []
        if revoked:
            assert board.building
            assert not board.workflows or not board.workflows.roles
        else:
            assert board.workflows is not None
            assert board.workflows.roles == ["lead"]
            assert board.workflows.counts["team"] == 3
            assert board.workflows.label_keys == ["rung"]


async def test_header_backfill_finds_rows_that_predate_the_facet_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backfill a built header missing facets and preserve any existing mark."""
    from selected_reads_support import selected_rows

    from ge_api.db.tables import AnalyzeBoardPart

    legacy, marked, current, configured = [_header(uuid4()) for _ in range(4)]
    for header in (legacy, marked, current, configured):
        header.public_rows = True
    fresh = _stored_row(current.dataset_id)
    fresh.payload.update(competitor_kind="single", workflow_enriched=True)
    fresh.public_row = stored_dataset_rounds.public_round(
        fresh, task_count=4, observed={}
    )
    stored = [
        legacy,
        marked,
        current,
        fresh,
        configured,
        _stored_row(configured.dataset_id),
        AnalyzeBoardPart(
            board_id=configured.board_id,
            part='["workflows"]',
            digest="old",
            content={"counts": {"team": 1}},
        ),
        AnalyzeBoardPart(
            board_id=current.board_id,
            part='["workflows"]',
            digest="current",
            content={},
        ),
        AnalyzeBoardPart(
            board_id=marked.board_id,
            part='["stale"]',
            digest="mark",
            content={"why": "data"},
        ),
    ]

    stale = []
    for field in ("payload", "public_row"):
        for marker in ({}, {"workflow_enriched": False}, {"workflow_enriched": None}):
            header = _header(uuid4())
            header.public_rows = True
            row = _stored_row(header.dataset_id)
            row.payload = fresh.payload.copy()
            row.public_row = fresh.public_row.copy()
            document = getattr(row, field)
            document.pop("workflow_enriched")
            document.update(marker)
            stale.append(header.dataset_id)
            stored.extend(
                [
                    header,
                    row,
                    AnalyzeBoardPart(
                        board_id=header.board_id,
                        part='["workflows"]',
                        digest="old",
                        content={"counts": {"single": 1}},
                    ),
                ]
            )

    @asynccontextmanager
    async def sessions() -> Any:
        """Apply the start pass selection to the stored headers."""
        session = MagicMock()
        session.execute = AsyncMock(
            side_effect=lambda stmt: _result(selected_rows(stmt, stored))
        )
        yield session

    monkeypatch.setattr(
        analyze_stats, "create_dataset_headers", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(analyze_stats, "mark_boards", AsyncMock())
    requested = MagicMock()
    monkeypatch.setattr(analyze_stats, "request_rebuilds", requested)
    monkeypatch.setattr(analyze_stats, "refresh_task_modes", AsyncMock())
    assert await analyze_stats._backfill_dataset_headers(sessions) == 8  # type: ignore[arg-type]
    assert set(requested.call_args.args[1]) == {
        ("dataset", legacy.dataset_id),
        ("dataset", configured.dataset_id),
        *(("dataset", dataset_id) for dataset_id in stale),
    }


@pytest.mark.parametrize("complete", [True, False])
async def test_workflow_part_can_predate_round_enrichment(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    """A data mark can leave a workflow summary beside a round without step data."""
    from selected_reads_support import selected_rows

    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.leaderboard_facets import FacetFilter

    header = _header(uuid4())
    _wire_stored_read(monkeypatch, marks={header.board_id: ("digest", "data")})
    row = _stored_row(
        header.dataset_id,
        complete=complete,
        missing_ordinals=None if complete else [0],
        covered_tasks=4 if complete else 3,
    )
    row.payload["competitor_kind"] = "single"
    part = AnalyzeBoardPart(
        board_id=header.board_id,
        part='["workflows"]',
        digest="old",
        content={"counts": {"single": 1}},
    )
    stored = [header, part, row, _stored_row(uuid4())]

    async def ready(statement: Any) -> bool:
        """Apply the scalar predicate to the stored rows for this header."""

        def exists(element: Any, **kw: Any) -> Any:
            """Evaluate each independent EXISTS against its own table."""
            if isinstance(element, sa.sql.selectable.Exists):
                query = element.element.element.with_only_columns(sa.literal(1))
                return sa.literal(bool(selected_rows(query, stored)))
            return None

        condition = sa.sql.visitors.replacement_traverse(
            statement.selected_columns[0], {}, exists
        )
        check = sa.select(StoredDatasetRounds.dataset_id).where(condition)
        return bool(selected_rows(check, stored))

    session = _ScriptedSession(
        header=header, scalars=[header.task_ids], executed=[_snapshot_rows()]
    )
    monkeypatch.setattr(session, "scalar", ready)
    filters = FacetFilter(step="verify", max_score=0, include_unscored=True)
    assert (await _read(session, header.dataset_id, filters=filters)).building
    row.payload["workflow_enriched"] = True
    assert not (await _read(session, header.dataset_id, filters=filters)).building


async def test_regrade_preserves_both_access_dependencies() -> None:
    """A replacement grade keeps both trials as access dependencies."""
    dataset, task, root, grade = uuid4(), uuid4(), uuid4(), uuid4()
    source = _stored_row(dataset, covered_tasks=1)
    fetched = {
        **stored_dataset_rounds.stored_round(source),
        "members": 1,
        "member_ids": [task],
        "member_ordinals": [1],
        "complete": True,
        "missing_ordinals": None,
        "dependencies": [root, grade],
        "counted": {str(grade): str(root)},
    }
    session = MagicMock(
        execute=AsyncMock(
            side_effect=[
                _result([fetched], mappings=True),
                _result([], mappings=True),
                _result([]),
            ]
        )
    )
    built = await stored_dataset_rounds.dataset_rounds_for_store(session, dataset)
    assert set(built.trial_ids) == {root, grade}
    [stored] = built.rounds
    assert "step_scores" not in stored.payload
    assert "counted" not in stored.payload


async def test_round_writer_labels_configured_lineups_before_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Complete and partial rounds share batch labels on REST and Zero."""
    from ge_api.services.evaluation_config import team_lineup

    dataset = uuid4()
    members = [uuid4(), uuid4()]
    rounds = []
    for i, version in enumerate(("1", "2")):
        lineup = team_lineup(
            {
                "lead": {
                    "cli": "codex",
                    "model": "m",
                    "reasoning": "high",
                    "harness_version": version,
                }
            }
        )
        assert lineup is not None
        seats, digest = lineup
        config = _config() | {
            "harness": "team-harness",
            "model_provider": "team-harness",
            "model_name": digest,
            "agent_options": {"seats": seats, "lineup_digest": digest},
        }
        source = _stored_row(
            dataset,
            digest=digest,
            config=config,
            complete=not i,
            covered_tasks=2 - i,
            missing_ordinals=[1] if i else None,
        )
        grades = [uuid4() for _ in range(source.covered_tasks)]
        rounds.append(
            {
                **stored_dataset_rounds.stored_round(source),
                "members": len(members),
                "member_ids": members,
                "member_ordinals": [1, 2],
                "complete": source.complete,
                "missing_ordinals": source.missing_ordinals,
                "dependencies": grades,
                "counted": {str(grade): str(grade) for grade in grades},
            }
        )
    reader = MagicMock(
        execute=AsyncMock(
            side_effect=[
                _result(rounds, mappings=True),
                _result([], mappings=True),
                _result([]),
            ]
        )
    )
    writer = MagicMock(
        execute=AsyncMock(return_value=_result([])),
        scalar=AsyncMock(return_value=uuid4()),
        scalars=AsyncMock(return_value=[]),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )
    parts = AsyncMock()
    monkeypatch.setattr(stored_dataset_rounds, "_write_parts", parts)
    built = await stored_dataset_rounds.dataset_rounds_for_store(reader, dataset)
    await stored_dataset_rounds._replace_rows(writer, dataset, built)
    [written] = [
        call.args[1] for call in writer.execute.await_args_list if len(call.args) == 2
    ]
    for key in ("payload", "public_row"):
        assert [r[key].get("competitor_kind") for r in written] == ["team", "team"]
        assert [r[key]["team"]["label"] for r in written] == [
            "m [lead codex m high 1]",
            "m [lead codex m high 2]",
        ]
        assert all("step_scores" not in r[key] for r in written)
    [write] = parts.await_args_list
    [part] = write.args[3]
    assert part.part == stored_dataset_rounds.WORKFLOWS
    assert part.content["counts"]["team"] == 2


@pytest.mark.parametrize("stored", [False, True], ids=["live", "legacy"])
@pytest.mark.parametrize("progress", [False, True], ids=["completed", "progress"])
async def test_round_labels_include_off_page_peers(
    monkeypatch: pytest.MonkeyPatch, stored: bool, progress: bool
) -> None:
    """A one-section read distinguishes teams against the other section's lineups."""
    from ge_api.services.evaluation_config import team_lineup

    dataset = uuid4()
    configs = {}
    for key, cli in [(DIGEST_A, "codex"), (DIGEST_B, "cursor")]:
        lineup = team_lineup(
            {
                "lead": {
                    "cli": cli,
                    "model": "m",
                    "reasoning": "high",
                    "harness_version": "1",
                }
            }
        )
        assert lineup is not None
        seats, digest = lineup
        configs[key] = _config() | {
            "model_provider": "team-harness",
            "model_name": digest,
            "harness": "team-harness",
            "agent_options": {"seats": seats, "lineup_digest": digest},
        }
    key = DIGEST_B if progress else DIGEST_A
    chosen = _stored_row(
        dataset,
        digest=key,
        config=configs[key],
        complete=not progress,
        covered_tasks=3 if progress else 4,
        missing_ordinals=[3] if progress else None,
    )
    section: Any = "progress" if progress else "completed"
    peers = [
        {
            "config_digest": None,
            "progress_config_digest": None,
            "peer_config_digest": digest,
            "peer_config": config,
            "peer_round_pool": "community",
            "peer_round_number": 1,
            "peer_counted": {str(uuid4()): str(uuid4())},
        }
        for digest, config in configs.items()
    ]
    if stored:
        header = _header(dataset)
        _wire_stored_read(monkeypatch)
        snapshot = _snapshot_rows(
            ranked=[] if progress else [(chosen, None, None)],
            nearest=chosen if progress else None,
        )
        snapshot.mappings().all()[:0] = peers
        page = await _read(
            _ScriptedSession(
                header=header, scalars=[header.task_ids], executed=[snapshot]
            ),
            dataset,
            section=section,
            limit=1,
        )
    else:
        monkeypatch.setattr(
            live_service, "scores_state", AsyncMock(return_value=(False, False))
        )
        monkeypatch.setattr(
            live_service, "observed_efforts", AsyncMock(return_value={})
        )
        projected = stored_dataset_rounds.stored_round(chosen)
        projected["counted"] = next(
            peer["peer_counted"] for peer in peers if peer["peer_config_digest"] == key
        )
        projected["contributors"][0]["display_name"] = "Alice"
        prefix = "progress_" if progress else ""
        row = {
            "members": 4,
            "total": int(not progress),
            "progress_total": int(progress),
            "config_digest": None,
            "progress_config_digest": None,
            "progress_config": None,
            "nearest_position": 0 if progress else None,
            "progress_missing_tasks": [],
            **{prefix + name: value for name, value in projected.items()},
        }
        session = MagicMock(
            execute=AsyncMock(
                side_effect=[
                    _result([(uuid4(), True) for _ in range(4)]),
                    _result([*peers, row], mappings=True),
                    _result([], mappings=True),
                    _result([]),
                ]
            )
        )
        page = await live_service.dataset_leaderboard(
            session,
            None,
            dataset,
            limit=1,
            offset=0,
            incomplete_offset=0,
            missing_limit=1,
            missing_offset=0,
            section=section,
        )
    shown = page.nearest_incomplete_round if progress else page.rows[0]
    assert shown is not None and shown.team is not None
    cli = "cursor" if progress else "codex"
    assert shown.team.label == f"m [lead {cli} m high 1]"


@pytest.mark.parametrize("unchanged", [True, False])
async def test_rebuild_writes_changed_workflows_only(
    monkeypatch: pytest.MonkeyPatch,
    unchanged: bool,
) -> None:
    """Rebuilding an empty leaderboard touches its facet part only on change."""
    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.analyze_parts import Part
    from ge_api.services.leaderboard_workflows import workflow_descriptor

    board = uuid4()
    facet = Part(stored_dataset_rounds.WORKFLOWS, workflow_descriptor().model_dump())
    before = facet.digest if unchanged else "prior"
    monkeypatch.setattr(stored_dataset_rounds, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        stored_dataset_rounds, "observed_efforts", AsyncMock(return_value={})
    )
    writes = []

    async def execute(query: Any) -> Any:
        """Read the existing part, keeping the payload of any upsert."""
        if query.is_insert and query.table.name == AnalyzeBoardPart.__tablename__:
            writes.append(query.compile().params["value"])
        return _result([(facet.part, before)])

    session = MagicMock(
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(return_value=board),
        flush=AsyncMock(),
    )
    await stored_dataset_rounds._replace_rows(
        session, uuid4(), stored_dataset_rounds.StoredDatasetBuild([], [], [])
    )
    assert writes == (
        []
        if unchanged
        else [
            {
                "modes": [],
                "roles": [],
                "label_keys": [],
                "steps": [],
                "counts": {"single": 0, "team": 0, "unresolved": 0},
            }
        ]
    )


async def test_round_step_scores_follow_the_counted_grade() -> None:
    """Access dependencies include older attempts that cannot supply a step score."""
    from selected_reads_support import bound

    dataset, task, root, grade, old = (uuid4() for _ in range(5))
    source = _stored_row(dataset, covered_tasks=1)
    fetched = {
        **stored_dataset_rounds.stored_round(source),
        "members": 1,
        "member_ids": [task],
        "member_ordinals": [1],
        "complete": True,
        "missing_ordinals": None,
        "dependencies": [root, grade, old],
        "counted": {str(grade): str(root)},
    }
    steps = [{"step_name": "review", "verifier_result": {"rewards": {"reward": 0.5}}}]

    async def read(query: Any) -> Any:
        """Return facts for the supplied grades, including an older version if asked."""
        if "members" in query.selected_columns:
            return _result([fetched], mappings=True)
        ids = {
            key for param in bound(query) if isinstance(param, list) for key in param
        }
        if "seat_name" in query.selected_columns:
            assert ids == {root}
            return _result([], mappings=True)
        return _result(
            [
                (key, steps, {"review/reward": score})
                for key, score in [(grade, 0.5), (root, 0.0), (old, 0.25)]
                if key in ids
            ]
        )

    session = MagicMock(execute=AsyncMock(side_effect=read))
    built = await stored_dataset_rounds.dataset_rounds_for_store(session, dataset)
    assert set(built.trial_ids) == {root, grade, old}
    [stored] = built.rounds
    assert stored.payload.get("step_scores") == {"review": 0.5}
    assert "counted" not in stored.payload
    assert stored.payload.get("workflow_enriched") is True
    public = stored_dataset_rounds.public_round(stored, task_count=1, observed={})
    assert public["step_scores"] == {"review": 0.5}
    assert "counted" not in public and public.get("workflow_enriched") is True


async def test_live_round_steps_stay_with_their_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One configuration has distinct results in two rounds and a partial third."""
    dataset = uuid4()
    grades = [uuid4() for _ in range(5)]
    monkeypatch.setattr(
        live_service, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(live_service, "observed_efforts", AsyncMock(return_value={}))

    def projected(index: int) -> dict[str, Any]:
        """Completed rounds also count a grade without steps."""
        row = stored_dataset_rounds.stored_round(
            _stored_row(dataset, covered_tasks=1 if index == 2 else 2)
        )
        row["contributors"][0]["display_name"] = "Alice"
        counted = {str(grades[index]): str(uuid4())}
        if index < 2:
            counted[str(grades[index + 3])] = str(uuid4())
        return dict(row, round_number=index + 1, counted=counted)

    progress = {"progress_" + key: val for key, val in projected(2).items()}
    window = [
        dict(
            projected(i),
            **progress,
            members=2,
            total=2,
            nearest_position=0,
            progress_total=1,
            progress_missing_tasks=[],
        )
        for i in range(2)
    ]
    steps = [{"step_name": "review", "verifier_result": {"rewards": {"reward": 1}}}]
    scores = [
        (grade, steps, {"review/reward": value})
        for grade, value in zip(grades[:3], (0.75, 0.5, 0.25), strict=True)
    ]
    session = MagicMock(
        execute=AsyncMock(
            side_effect=[
                _result([(uuid4(), True), (uuid4(), True)]),
                _result(window, mappings=True),
                _result([], mappings=True),
                _result(scores),
            ]
        )
    )
    board = await live_service.dataset_leaderboard(
        session,
        None,
        dataset,
        limit=2,
        offset=0,
        incomplete_offset=0,
        missing_limit=1,
        missing_offset=0,
    )
    assert [row.step_scores for row in board.rows] == [
        {"review": 0.75},
        {"review": 0.5},
    ]
    assert board.nearest_incomplete_round is not None
    assert board.nearest_incomplete_round.step_scores == {"review": 0.25}
