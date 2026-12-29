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
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BinaryExpression

from ge_api.db.tables import JobOutcome
from ge_api.services import (
    analyze_parts,
    analyze_stats,
    score_projection,
    stored_dataset_rounds,
)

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


def test_withdrawal_sql_invariants() -> None:
    """Verify DDL invariants: unified settle flags, `FOR NO KEY UPDATE` round
    serialization, hidden-gap backfill, and zero mark writes in settle."""
    from ge_api.services.stored_dataset_round_withdrawal import (
        BACKFILL_STORED_ROUNDS,
        LATEST_ANALYSIS_HELPER_FN,
        SETTLE_FN,
        withdrawal_sql,
    )

    sql = "\n".join(withdrawal_sql())
    assert "OLD.visibility = 'benchmark' AND NEW.visibility <> 'benchmark'" in sql
    assert "refresh_stored_page_flags" not in sql
    assert "refresh_stored_page_mark_flag" not in sql
    assert "zz_sdr_flag_score_queue_write" in sql
    assert "zz_sdr_flag_board_mark_delete" in sql
    assert "FOR NO KEY UPDATE" in LATEST_ANALYSIS_HELPER_FN
    assert "unnest(r.missing_ordinals)" in BACKFILL_STORED_ROUNDS
    assert "UPDATE analyze_board_parts" not in SETTLE_FN
    assert "INSERT INTO analyze_board_parts" not in SETTLE_FN
    assert "DELETE FROM analyze_board_parts" not in SETTLE_FN
    assert "JOIN queued_tasks qt ON qt.task_id = r.task_id" not in SETTLE_FN
    assert "ORDER BY s.dataset_id FOR UPDATE" in SETTLE_FN


async def _commit_a_job_change(
    monkeypatch: pytest.MonkeyPatch,
    *,
    purged: bool = False,
    by_insert: bool = False,
    **facts: bool,
) -> SimpleNamespace:
    """Commit a change of one job on two tasks, *facts* over a job with one public
    trial; the drain it asked for, its own projection and the session."""
    job = uuid4()
    stored = {
        "job_id": job,
        "holds_trial": True,
        "counted_trial": True,
        "private": False,
        "owner_only": False,
        "draft": False,
        **facts,
    }
    rows = [
        SimpleNamespace(
            queue_id=order,
            task_org="acme",
            task_name=name,
            job_id=job,
            queued_by_insert=by_insert,
            drain_only=False,
            in_commit=True,
        )
        for order, name in enumerate(("a", "b"))
    ]

    async def run(statement: Any) -> Any:
        """The queue's rows, else the job's facts by the names the read gives."""
        names = statement.selected_columns.keys()
        if "queue_id" in names:
            return MagicMock(all=lambda: rows)
        return [SimpleNamespace(**{name: stored[name] for name in names})]

    session = MagicMock(info={}, flush=AsyncMock())
    session.execute = AsyncMock(side_effect=run)
    session.scalars = AsyncMock(return_value=[] if purged else [job])
    asked, projected = MagicMock(), AsyncMock()
    monkeypatch.setattr(score_projection, "can_drain", lambda: True)
    monkeypatch.setattr(score_projection, "request_score_drain", asked)
    monkeypatch.setattr(score_projection, "drain", projected)
    await score_projection.project_pending(session)
    return SimpleNamespace(asked=asked, projected=projected, session=session)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"private": True}, id="private"),
        pytest.param({"owner_only": True}, id="owner-only-trial"),
        pytest.param({"draft": True}, id="draft"),
        pytest.param({"holds_trial": False}, id="last-trial-gone"),
        pytest.param({"purged": True}, id="purged"),
        pytest.param({"purged": True, "by_insert": True}, id="purged-insert"),
    ],
)
async def test_a_job_change_that_withdraws_a_score_projects_in_its_commit(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, bool]
) -> None:
    """Each change that can take a shown score away is projected by its own commit,
    never left for the drain."""
    commit = await _commit_a_job_change(monkeypatch, **change)

    commit.projected.assert_awaited_once()
    commit.asked.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({}, id="public-trial"),
        pytest.param({"holds_trial": False, "counted_trial": False}, id="launch"),
        pytest.param(
            {"holds_trial": False, "counted_trial": False, "private": True},
            id="private-launch",
        ),
        pytest.param(
            {"holds_trial": False, "counted_trial": False, "draft": True},
            id="draft-launch",
        ),
        pytest.param({"private": True, "by_insert": True}, id="insert"),
    ],
)
async def test_a_job_change_that_withdraws_nothing_waits_for_the_drain(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, bool]
) -> None:
    """A launch holds no trial and no stored row counts one, so it withdraws nothing,
    a private or draft one's too; nor does a public job's change or an insert."""
    commit = await _commit_a_job_change(monkeypatch, **change)

    commit.asked.assert_called_once_with(commit.session)
    commit.projected.assert_not_awaited()


def test_the_withdrawal_read_asks_for_privacy_draft_and_a_counted_trial() -> None:
    """The facts come from the job's config, its trials, its draft link and the trial
    count its stored row still holds."""
    compiled = str(
        score_projection._withdrawable([uuid4()]).compile(dialect=postgresql.dialect())
    )
    assert "harbor_job_config" in compiled
    assert "trials.owner_only" in compiled
    assert "draft_revision_runs" in compiled
    assert "job_outcomes.trial_count >" in compiled


def test_a_stored_row_that_counts_no_trial_is_no_lost_trial() -> None:
    """A launch whose stored row says 0 trials lost none, so the read's own comparison
    is false for 0 and true for any trial counted."""
    trial_count = JobOutcome.__table__.c.trial_count
    [counts] = [
        clause
        for clause in visitors.iterate(score_projection._withdrawable([uuid4()]))
        if isinstance(clause, BinaryExpression) and clause.left.compare(trial_count)
    ]
    decide: Any = counts.operator
    decided = [decide(stored, counts.right.value) for stored in (0, 1, 5)]
    assert decided == [False, True, True]


async def test_rebuild_rounds_header_fences_withdrawal_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_rebuild_rounds_header` captures `withdrawal_seq` and mark digest before
    scoring and skips writing rows (`again=True`) if `withdrawal_seq` advances."""
    dataset_id, board_id = uuid4(), uuid4()
    built = stored_dataset_rounds.StoredDatasetBuild(
        task_ids=[uuid4()],
        trial_ids=[uuid4()],
        gap_task_ids=[],
        complete_round_count=1,
        rounds=[],
    )
    writes: list[Any] = []
    call_order: list[str] = []

    class _FakeSession:
        """Minimal async session double returning a fixed `withdrawal_seq`."""

        def __init__(self, seq_value: int) -> None:
            """Store the sequence value returned by `scalar`."""
            self.seq_value = seq_value

        @asynccontextmanager
        async def begin(self) -> Any:
            """Yield self as an active transaction."""
            yield self

        async def get(self, model: Any, key: Any, **kwargs: Any) -> Any:
            """Return a publication stub for `CanonicalDatasetPublication`."""
            if model.__name__ == "CanonicalDatasetPublication":
                return SimpleNamespace(dataset_id=dataset_id)
            return None

        async def scalar(self, statement: Any) -> Any:
            """Return the scripted `withdrawal_seq`."""
            return self.seq_value

        async def scalars(self, statement: Any) -> Any:
            """Return the single board id."""
            return [board_id]

        async def execute(self, statement: Any) -> Any:
            """Return a single published header row."""
            res = MagicMock()
            res.all.return_value = [
                SimpleNamespace(
                    dataset_id=dataset_id,
                    board_id=board_id,
                    published=True,
                    public_rows=True,
                )
            ]
            return res

    sessions_list = [
        _FakeSession(3),  # initial header check
        _FakeSession(3),  # read session (captures pre_seq=3 and mark digest d1)
        _FakeSession(4),  # store session (sees current_seq=4 != 3 -> skip store)
        _FakeSession(4),  # post-step remark check
    ]

    @asynccontextmanager
    async def _sessions() -> Any:
        """Yield the next scripted session."""
        yield sessions_list.pop(0)

    async def _marks_tracker(*args: Any, **kwargs: Any) -> dict[UUID, tuple[str, str]]:
        """Record when `marks_of` runs relative to scoring."""
        call_order.append("marks_of")
        return {board_id: ("d1", "data")}

    async def _score_tracker(*args: Any, **kwargs: Any) -> Any:
        """Record when `dataset_rounds_for_store` runs."""
        call_order.append("score")
        return built

    monkeypatch.setattr(analyze_stats, "reading", lambda s: s)
    monkeypatch.setattr(
        analyze_stats, "marks_of", AsyncMock(side_effect=_marks_tracker)
    )
    monkeypatch.setattr(analyze_stats, "scored_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "_lock_dataset", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_moved", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "_remarked", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "clear_mark", AsyncMock())
    monkeypatch.setattr(
        analyze_stats, "dataset_rounds_for_store", AsyncMock(side_effect=_score_tracker)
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
    # `_rebuild_rounds_header` no longer calls `marks_of` inside `refresh`; only
    # `_owner_marks` and `_rebuild_step`'s pre-scoring `seen` read call it.
    assert call_order[-1] == "score"


async def test_rebuild_rounds_header_takes_the_mark_before_the_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store takes the dataset key, the board's mark row, then the header: a score
    marks the board before its commit locks the header, so they never cross."""
    dataset_id, board_id = uuid4(), uuid4()
    took: list[str] = []
    header = SimpleNamespace(
        dataset_id=dataset_id, board_id=board_id, published=True, public_rows=True
    )

    async def execute(statement: Any) -> Any:
        """Record a locking read of the header board's mark row."""
        compiled = statement.compile(dialect=postgresql.dialect())
        if "FOR UPDATE" in str(compiled):
            assert "FROM analyze_board_parts" in str(compiled)
            assert [board_id] in compiled.params.values()
            took.append("mark")
        return MagicMock(all=MagicMock(return_value=[header]))

    def step(name: str, result: Any = None) -> AsyncMock:
        """A stand-in that records when the store reaches it."""

        def record(*args: Any, **kwargs: Any) -> Any:
            """Record this step before returning its answer."""
            took.append(name)
            return result

        return AsyncMock(side_effect=record)

    session = MagicMock(
        execute=execute, get=AsyncMock(), scalar=AsyncMock(return_value=7)
    )

    @asynccontextmanager
    async def _sessions() -> Any:
        """Yield the one session double."""
        yield session

    session.begin = _sessions
    marks = {board_id: ("d1", "data")}
    monkeypatch.setattr(analyze_stats, "reading", lambda s: s)
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value=marks))
    monkeypatch.setattr(analyze_stats, "scored_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "dataset_rounds_for_store", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_remarked", AsyncMock(return_value=False))
    monkeypatch.setattr(analyze_stats, "_lock_dataset", step("dataset"))
    monkeypatch.setattr(analyze_stats, "_moved", step("moved", False))
    monkeypatch.setattr(analyze_stats, "_lock_header", step("header", 7))
    monkeypatch.setattr(analyze_stats, "write_dataset_rounds", step("store"))
    monkeypatch.setattr(analyze_stats, "clear_mark", step("clear"))

    result = await analyze_stats._rebuild_rounds_header(_sessions, dataset_id)  # type: ignore[arg-type]
    assert result.failed is False
    assert took == ["dataset", "mark", "moved", "header", "store", "clear"]


async def test_lock_marks_takes_rows_in_board_order() -> None:
    """Boards given out of order are locked by board id, as `mark_boards` writes them,
    so a score marking two boards and a rebuild holding both never cross."""
    low, high = sorted((uuid4(), uuid4()))
    session = MagicMock(execute=AsyncMock())

    await analyze_parts.lock_marks(session, [high, low])

    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).split())
    assert sql.endswith("ORDER BY analyze_board_parts.board_id FOR UPDATE")
    assert [high, low] in compiled.params.values()
    assert analyze_parts.MARK in compiled.params.values()


async def test_marked_owners_and_rebuild_recover_withdrawn_unmarked_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`marked_owners(owed=True)` includes unpublished `StoredDatasetRounds` with no
    mark, and `_rebuild_rounds_header` rebuilds an unmarked withdrawn header."""
    dataset_id, board_id = uuid4(), uuid4()
    session = MagicMock()
    session.scalars = AsyncMock(side_effect=[[], [], [], [], [], [], [], [dataset_id]])
    monkeypatch.setattr(
        analyze_stats, "marked_model_group_owners", AsyncMock(return_value=set())
    )

    owners = await analyze_stats.marked_owners(session, owed=True)
    assert ("dataset", dataset_id) in owners

    written: list[UUID] = []
    built = stored_dataset_rounds.StoredDatasetBuild(
        task_ids=[uuid4()],
        trial_ids=[],
        gap_task_ids=[],
        complete_round_count=0,
        rounds=[],
    )

    class _RecoverSession:
        """Minimal session double with an unmarked `published=False` header."""

        @asynccontextmanager
        async def begin(self) -> Any:
            """Yield self as an active transaction."""
            yield self

        async def get(self, model: Any, key: Any, **kwargs: Any) -> Any:
            """Return a publication stub for `CanonicalDatasetPublication`."""
            if model.__name__ == "CanonicalDatasetPublication":
                return SimpleNamespace(dataset_id=dataset_id)
            return None

        async def scalar(self, statement: Any) -> Any:
            """Return a stable `withdrawal_seq` of 7."""
            return 7

        async def scalars(self, statement: Any) -> Any:
            """Return the board id."""
            return [board_id]

        async def execute(self, statement: Any) -> Any:
            """Return an unpublished header row."""
            res = MagicMock()
            res.all.return_value = [
                SimpleNamespace(
                    dataset_id=dataset_id,
                    board_id=board_id,
                    published=False,
                    public_rows=True,
                )
            ]
            return res

    @asynccontextmanager
    async def _sessions() -> Any:
        """Yield a fresh recovery session."""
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
    # The fields `dataset_rounds` gives every round, which the payload keeps.
    measured = {
        "config": {
            "model_provider": "openai",
            "model_name": "gpt-5",
            "harness": "codex",
            "harness_version": "0.100.0",
            "reasoning_effort": "high",
            "agent_options": {},
            "environment": {"kind": "docker"},
        },
        "credential_sources": [],
        "cost_usd": 0.4,
        "cost_covered_tasks": 1,
        "runtime_seconds": 12.5,
        "runtime_covered_tasks": 1,
        "attempt_count": 1,
        "imported_task_count": 0,
        "older_version_task_count": 0,
    }
    rows = [
        {
            **measured,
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
            "counted": {str(tr1): str(tr1)},
        },
        {
            **measured,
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
            "counted": {str(tr2): str(tr2)},
        },
    ]
    res = MagicMock()
    res.mappings.return_value.all.return_value = rows
    session = MagicMock()
    empty = MagicMock()
    empty.mappings.return_value.all.return_value = empty.all.return_value = []
    session.execute = AsyncMock(side_effect=[res, empty, empty])

    built = await stored_dataset_rounds.dataset_rounds_for_store(session, dataset_id)
    assert built.complete_round_count == 1
    assert set(built.gap_task_ids) == {t2, t3}
    assert t1 not in built.gap_task_ids

    board_id = uuid4()
    writer = MagicMock()
    writer.execute = AsyncMock(return_value=MagicMock())
    writer.scalars = AsyncMock(return_value=[t1, t2, t3])
    writer.scalar = AsyncMock(return_value=board_id)
    writer.flush = AsyncMock()
    writer.add_all = MagicMock()
    original_scores_state = stored_dataset_rounds.scores_state
    original_marks_of = stored_dataset_rounds.marks_of
    try:
        stored_dataset_rounds.scores_state = AsyncMock(return_value=(False, False))
        stored_dataset_rounds.marks_of = AsyncMock(
            return_value={board_id: ("d1", "data")}
        )
        await stored_dataset_rounds._replace_rows(writer, dataset_id, built)
    finally:
        stored_dataset_rounds.scores_state = original_scores_state
        stored_dataset_rounds.marks_of = original_marks_of

    update_stmt = writer.execute.call_args_list[0].args[0]
    compiled = str(update_stmt.compile(dialect=postgresql.dialect()))
    params = update_stmt.compile(dialect=postgresql.dialect()).params
    for col in (
        "published",
        "gap_task_ids",
        "complete_round_count",
        "scores_updating",
        "scores_stale",
    ):
        assert col in compiled
    # While a mark is still present before `clear_mark`, `_replace_rows` keeps
    # `scores_updating=True`; commit-time `zz_sdr_flag_board_mark_delete` clears it
    # only if `clear_mark` actually deletes the mark.
    assert params["scores_updating"] is True
