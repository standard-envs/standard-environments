"""Mocked unit tests for stored dataset round withdrawal, fencing, and recovery."""

from __future__ import annotations

import importlib.util
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import analyze_stats, score_projection, stored_dataset_rounds

MIGRATION = (
    Path(__file__).parents[1]
    / "migrations/versions/20261216_stored_dataset_round_withdrawal.py"
)
NOW = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)


def _load_migration() -> Any:
    """Import the withdrawal migration module from disk."""
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_stored_dataset_round_withdrawal_sql_parity() -> None:
    """Migration SQL matches `stored_dataset_round_withdrawal.py`, and downgrade drops
    every added trigger, function, table, and column."""
    from ge_api.services.stored_dataset_round_withdrawal import (
        withdrawal_downgrade_sql,
        withdrawal_sql,
    )

    migration = _load_migration()
    migration.op = MagicMock()
    migration.upgrade()
    ran_up = [call.args[0] for call in migration.op.execute.call_args_list]
    stated_up = list(withdrawal_sql())
    for stmt in stated_up:
        assert stmt in ran_up

    migration.op = MagicMock()
    migration.downgrade()
    ran_down = [call.args[0] for call in migration.op.execute.call_args_list]
    for stmt in withdrawal_downgrade_sql():
        assert stmt in ran_down
    dropped_tables = [call.args[0] for call in migration.op.drop_table.call_args_list]
    assert "stored_dataset_rounds_pending" in dropped_tables
    dropped_cols = [
        (call.args[0], call.args[1]) for call in migration.op.drop_column.call_args_list
    ]
    for col in (
        "published",
        "complete_round_count",
        "scores_updating",
        "scores_stale",
        "gap_task_ids",
        "withdrawal_seq",
    ):
        assert ("stored_dataset_rounds", col) in dropped_cols
    assert ("completed_rounds", "latest_analysis_id") in dropped_cols


def test_withdrawal_trigger_clauses() -> None:
    """Generated SQL covers all 7 narrowing tables with WHEN/UPDATE OF guards,
    set-based commit settlement in dataset_id order, kept-regrade roots, and notify."""
    from ge_api.services.stored_dataset_round_withdrawal import withdrawal_sql

    sql = "\n".join(withdrawal_sql())
    assert "DEFERRABLE INITIALLY DEFERRED" in sql
    assert "ORDER BY s.dataset_id FOR UPDATE" in sql
    assert "DELETE FROM stored_dataset_rounds_pending" in sql
    assert "UPDATE analyze_board_parts" not in sql
    assert "INSERT INTO analyze_board_parts" not in sql
    assert "DELETE FROM analyze_board_parts" not in sql
    assert "r.job_id IS NOT NULL" in sql
    assert "root_trial_id" in sql
    assert "gap_task_ids" in sql
    assert "OLD.published IS DISTINCT FROM NEW.published" in sql
    assert "pg_notify('ge_live_changes', 'leaderboard:' || NEW.dataset_id)" in sql
    assert "latest_analysis_id" in sql
    # Hot tables use column-limited UPDATE OF / WHEN guards.
    assert (
        "AFTER UPDATE OF visibility, state, generated_origin, org, name,"
        " version, digest ON tasks"
    ) in sql
    assert "AFTER UPDATE OF visibility, state ON tasks" in sql
    assert "AFTER UPDATE OF purged_at, harbor_job_config ON job_submissions" in sql
    assert "AFTER UPDATE OF owner_only, job_id, task_id, task_digest ON trials" in sql
    assert "AFTER INSERT ON analyses" in sql
    assert (
        "AFTER UPDATE OF status, owner_only, round_id, round_revision,"
        " created_at ON analyses"
    ) in sql
    assert "AFTER INSERT ON analyze_board_parts" in sql
    assert "AFTER UPDATE OF value ON analyze_board_parts" in sql
    assert "AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_tasks" in sql
    assert "AFTER UPDATE OR DELETE ON task_run_returns" in sql
    assert "AFTER INSERT OR UPDATE OF job_id ON draft_revision_runs" in sql


async def test_score_projection_removes_covers_privacy_draft_and_trial_delete() -> None:
    """`_removes` returns True for private jobs, owner-only trials, draft runs,
    and jobs with no remaining trials, while returning False for a normal public job."""
    job_id = uuid4()
    row = SimpleNamespace(job_id=job_id, queued_by_insert=False)

    async def _run_removes(alive_jobs: list[UUID], *, hidden_or_empty: bool) -> bool:
        session = MagicMock()
        session.scalars = AsyncMock(return_value=alive_jobs)
        session.scalar = AsyncMock(return_value=hidden_or_empty)
        return await score_projection._removes(session, [row])

    # Alive public job with non-private trial and no draft -> False.
    assert await _run_removes([job_id], hidden_or_empty=False) is False
    # Alive job that is private, owner-only, draft-linked, or trial-less -> True.
    assert await _run_removes([job_id], hidden_or_empty=True) is True
    # Purged job -> True (without needing the second check).
    assert await _run_removes([], hidden_or_empty=False) is True

    # Verify the second query covers privacy, owner_only, draft, and missing trial.
    session = MagicMock()
    session.scalars = AsyncMock(return_value=[job_id])
    session.scalar = AsyncMock(return_value=False)
    await score_projection._removes(session, [row])
    stmt = session.scalar.call_args.args[0]
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "harbor_job_config" in compiled
    assert "trials.owner_only" in compiled
    assert "draft_revision_runs" in compiled
    assert "NOT (EXISTS" in compiled


async def test_rebuild_rounds_header_fences_withdrawal_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_rebuild_rounds_header` captures `withdrawal_seq` before scoring and skips
    writing rows (returning `again=True`) if it advances before the store commit."""
    dataset_id, board_id = uuid4(), uuid4()
    built = stored_dataset_rounds.StoredDatasetBuild(
        task_ids=[uuid4()],
        trial_ids=[uuid4()],
        gap_task_ids=[],
        complete_round_count=1,
        rounds=[],
    )
    writes: list[Any] = []

    class _FakeSession:
        def __init__(self, seq_value: int) -> None:
            self.seq_value = seq_value

        @asynccontextmanager
        async def begin(self) -> Any:
            yield self

        async def get(self, model: Any, key: Any, **kwargs: Any) -> Any:
            if model.__name__ == "CanonicalDatasetPublication":
                return SimpleNamespace(dataset_id=dataset_id)
            return None

        async def scalar(self, statement: Any) -> Any:
            return self.seq_value

        async def scalars(self, statement: Any) -> Any:
            return [board_id]

        async def execute(self, statement: Any) -> Any:
            res = MagicMock()
            res.all.return_value = [
                SimpleNamespace(
                    dataset_id=dataset_id,
                    board_id=board_id,
                    published=True,
                )
            ]
            return res

    # Sequence advances from 3 (before scoring) to 4 (at store commit).
    sessions_list = [
        _FakeSession(3),  # initial header check
        _FakeSession(3),  # read session (captures pre_seq=3)
        _FakeSession(4),  # store session (sees current_seq=4 != 3 -> skip store)
        _FakeSession(4),  # post-step remark check
    ]

    @asynccontextmanager
    async def _sessions() -> Any:
        yield sessions_list.pop(0)

    monkeypatch.setattr(analyze_stats, "reading", lambda s: s)
    monkeypatch.setattr(
        analyze_stats, "marks_of", AsyncMock(return_value={board_id: ("d1", "data")})
    )
    monkeypatch.setattr(analyze_stats, "scored_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "_lock_dataset", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_moved", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "_remarked", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "clear_mark", AsyncMock())
    monkeypatch.setattr(
        analyze_stats, "dataset_rounds_for_store", AsyncMock(return_value=built)
    )
    monkeypatch.setattr(
        analyze_stats,
        "write_dataset_rounds",
        AsyncMock(side_effect=lambda *a, **kw: writes.append(a)),
    )
    monkeypatch.setattr(analyze_stats, "_lock_header", AsyncMock(return_value=4))

    result = await analyze_stats._rebuild_rounds_header(_sessions, dataset_id)  # type: ignore[arg-type]
    assert result.again is True
    assert writes == []


async def test_marked_owners_and_rebuild_recover_withdrawn_unmarked_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`marked_owners(owed=True)` includes unpublished `StoredDatasetRounds` with no
    mark, and `_rebuild_rounds_header` rebuilds an unmarked withdrawn header."""
    dataset_id, board_id = uuid4(), uuid4()
    session = MagicMock()
    # 3 benchmark tables + 4 dataset tables + 1 unpublished StoredDatasetRounds check.
    session.scalars = AsyncMock(side_effect=[[], [], [], [], [], [], [], [dataset_id]])
    monkeypatch.setattr(
        analyze_stats, "marked_model_group_owners", AsyncMock(return_value=set())
    )

    owners = await analyze_stats.marked_owners(session, owed=True)
    assert ("dataset", dataset_id) in owners

    # Verify _rebuild_rounds_header proceeds when marks is empty and published=False.
    written: list[UUID] = []
    built = stored_dataset_rounds.StoredDatasetBuild(
        task_ids=[uuid4()],
        trial_ids=[],
        gap_task_ids=[],
        complete_round_count=0,
        rounds=[],
    )

    class _RecoverSession:
        @asynccontextmanager
        async def begin(self) -> Any:
            yield self

        async def get(self, model: Any, key: Any, **kwargs: Any) -> Any:
            if model.__name__ == "CanonicalDatasetPublication":
                return SimpleNamespace(dataset_id=dataset_id)
            return None

        async def scalar(self, statement: Any) -> Any:
            return 7

        async def scalars(self, statement: Any) -> Any:
            return [board_id]

        async def execute(self, statement: Any) -> Any:
            res = MagicMock()
            res.all.return_value = [
                SimpleNamespace(
                    dataset_id=dataset_id,
                    board_id=board_id,
                    published=False,
                )
            ]
            return res

    @asynccontextmanager
    async def _sessions() -> Any:
        yield _RecoverSession()

    monkeypatch.setattr(analyze_stats, "reading", lambda s: s)
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "scored_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "_lock_dataset", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_moved", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "_remarked", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "clear_mark", AsyncMock())
    monkeypatch.setattr(
        analyze_stats, "dataset_rounds_for_store", AsyncMock(return_value=built)
    )
    monkeypatch.setattr(
        analyze_stats,
        "write_dataset_rounds",
        AsyncMock(side_effect=lambda _w, did, _b, **kw: written.append(did)),
    )
    monkeypatch.setattr(analyze_stats, "_lock_header", AsyncMock(return_value=7))

    result = await analyze_stats._rebuild_rounds_header(_sessions, dataset_id)  # type: ignore[arg-type]
    assert result.failed is False
    assert written == [dataset_id]


async def test_dataset_rounds_for_store_gap_task_ids_and_complete_count() -> None:
    """`dataset_rounds_for_store` derives `gap_task_ids` and `complete_round_count`;
    `_replace_rows` persists both along with `published` and score flags."""
    dataset_id = uuid4()
    t1, t2, t3 = uuid4(), uuid4(), uuid4()
    tr1, tr2 = uuid4(), uuid4()
    rows = [
        {
            "members": 3,
            "member_ids": [t1, t2, t3],
            "member_ordinals": [1, 2, 3],
            "config_digest": f"sha256:{'a' * 64}",
            "round_pool": "community",
            "round_number": 1,
            "complete": True,
            "score": 1.0,
            "completed_at": NOW,
            "covered_tasks": 3,
            "judges": [],
            "contributors": [],
            "missing_ordinals": None,
            "dependencies": [tr1],
        },
        {
            "members": 3,
            "member_ids": [t1, t2, t3],
            "member_ordinals": [1, 2, 3],
            "config_digest": f"sha256:{'b' * 64}",
            "round_pool": "community",
            "round_number": 1,
            "complete": False,
            "score": 0.5,
            "completed_at": NOW,
            "covered_tasks": 1,
            "judges": [],
            "contributors": [],
            "missing_ordinals": [2, 3],
            "dependencies": [tr2],
        },
    ]
    res = MagicMock()
    res.mappings.return_value.all.return_value = rows
    session = MagicMock()
    session.execute = AsyncMock(return_value=res)

    built = await stored_dataset_rounds.dataset_rounds_for_store(session, dataset_id)
    assert built.complete_round_count == 1
    assert set(built.gap_task_ids) == {t2, t3}
    assert t1 not in built.gap_task_ids

    # Verify _replace_rows writes published=True, gap_task_ids, complete_round_count,
    # scores_updating, and scores_stale.
    writer = MagicMock()
    writer.execute = AsyncMock()
    writer.scalars = AsyncMock(return_value=[t1, t2, t3])
    writer.scalar = AsyncMock(return_value=uuid4())
    writer.flush = AsyncMock()
    writer.add_all = MagicMock()
    # Patch scores_state and marks_of inside stored_dataset_rounds.
    original_scores_state = stored_dataset_rounds.scores_state
    original_marks_of = stored_dataset_rounds.marks_of
    try:
        stored_dataset_rounds.scores_state = AsyncMock(return_value=(True, False))
        stored_dataset_rounds.marks_of = AsyncMock(return_value={})
        await stored_dataset_rounds._replace_rows(writer, dataset_id, built)
    finally:
        stored_dataset_rounds.scores_state = original_scores_state
        stored_dataset_rounds.marks_of = original_marks_of

    update_stmt = writer.execute.call_args_list[0].args[0]
    compiled = str(update_stmt.compile(dialect=postgresql.dialect()))
    for col in (
        "published",
        "gap_task_ids",
        "complete_round_count",
        "scores_updating",
        "scores_stale",
    ):
        assert col in compiled
