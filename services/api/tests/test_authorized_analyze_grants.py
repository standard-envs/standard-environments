"""Authorized Analyze board grants: owner/admin answers, inputs, startup backfill,
drain lifecycle, and migration/ORM schema contracts (STA-1034, ADR-0125)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import selected_rows
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    AnalyzeBoardGrant,
    AnalyzeBoardState,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardModelSettings,
    PublicAnalyzeArchive,
    PublicAnalyzeBoard,
    PublicAnalyzeState,
    User,
)
from ge_api.services import (
    analyze_stats,
    authorized_analyze_grants,
    board_keys,
    public_analyze_inputs,
)
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import Role


def _status_inputs(
    monkeypatch: pytest.MonkeyPatch, board_id: Any, reason: str = "score"
) -> AsyncMock:
    """Stub board-intrinsic and viewer status helpers for DB-free unit tests."""
    grades = AsyncMock(
        return_value=[
            SimpleNamespace(run_trial_id=uuid4(), reward=1.0, status="scored")
        ]
    )
    monkeypatch.setattr(analyze_stats, "visible_grades", grades)
    monkeypatch.setattr(
        analyze_stats, "built_boards", AsyncMock(return_value={board_id})
    )
    monkeypatch.setattr(
        analyze_stats, "marks_of", AsyncMock(return_value={board_id: ("mark", reason)})
    )
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, True))
    )
    monkeypatch.setattr(
        analyze_stats, "board_judging", AsyncMock(return_value={"configs": []})
    )
    monkeypatch.setattr(
        analyze_stats, "board_invented_claims", AsyncMock(return_value={"configs": []})
    )
    return grades


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "private",
        "archived",
        "public_proof_failed",
        "owner_only_trial",
        "owner_only_judge",
        "hidden_task",
        "inactive_owner",
        "empty_targets",
    ],
)
async def test_authorized_answers_grants_owner_and_admin_sharing_intrinsic_status(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner (priority 1) and admin (priority 2) grants share intrinsic status reads
    when their `(main, judge, pending)` matches and isolate owner-only evidence."""
    now = datetime.now(UTC)
    owner = User(
        user_id="owner",
        role=Role.CONTRIBUTOR,
        is_active=case != "inactive_owner",
    )
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner.user_id,
        name="Private bench",
        visibility="public" if case == "public_proof_failed" else "private",
        published_at=now if case == "public_proof_failed" else None,
        archived_at=now if case == "archived" else None,
        deletion_started_at=None,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    main = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=uuid4(),
        partition_id="",
        is_default=True,
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        group_position=0,
    )
    judge = AnalyzeJudgeStats(
        board_id=uuid4(),
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
    )

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Return matching custom group/benchmark/user tuples."""
        if "analyze_model_stats" in str(statement):
            return []
        return [(main, benchmark, owner)]

    async def hidden(_session, principal, ids, benchmark_id=None):
        """Hide one task for non-admin owner when testing hidden-task refusal."""
        if (
            case == "hidden_task"
            and not principal.is_admin
            and main.trial_ids[0] in ids
        ):
            return {"org/secret": "hidden task 1"}, {}
        return {}, {}

    async def readable(_session, principal, _benchmark, trials, _runs):
        """Owner reads owner-only runs and judge; admin is refused owner-only rows."""
        if principal.user_id == owner.user_id:
            return True
        if case == "owner_only_trial":
            return False
        if case == "owner_only_judge":
            return judge.trial_ids[0] not in trials
        return True

    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = execute
    session.get.return_value = judge
    session.scalars.return_value = [main]
    owner_stub = SimpleNamespace(definitions=AsyncMock(return_value=[]))
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner_stub)
    monkeypatch.setattr(analyze_stats, "saved_groups", lambda _: [main])
    monkeypatch.setattr(analyze_stats, "_saved_families", AsyncMock(return_value=set()))
    monkeypatch.setattr(analyze_stats, "_hidden_tasks", hidden)
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", readable)
    grades = _status_inputs(monkeypatch, main.board_id)
    scores_mock = analyze_stats.scores_state
    marks_mock = analyze_stats.marks_of
    built_mock = analyze_stats.built_boards
    assert isinstance(scores_mock, AsyncMock)
    assert isinstance(marks_mock, AsyncMock)
    assert isinstance(built_mock, AsyncMock)

    targets = [] if case == "empty_targets" else [main.board_id]
    grants, states = await authorized_analyze_grants.authorized_answers(
        session, targets
    )

    if case == "empty_targets":
        assert not grants and not states
        grades.assert_not_awaited()
        return

    by_key = {row.key: row for row in grants}
    state_by_key = {row.key: row for row in states}
    if case in {"private", "archived", "public_proof_failed"}:
        assert set(by_key) == {"user:owner", EVIDENCE_KEY} and not state_by_key
        assert by_key["user:owner"].priority == 1
        assert by_key[EVIDENCE_KEY].priority == 2
        assert by_key["user:owner"].owner_kind == "benchmark"
        assert by_key["user:owner"].owner_id == benchmark.benchmark_id
        assert by_key["user:owner"].judge_board_id == judge.board_id
        assert by_key[EVIDENCE_KEY].judge_board_id == judge.board_id
        assert scores_mock.await_count == 1
        assert marks_mock.await_count == 1
        assert built_mock.await_count == 1
        assert grades.await_count == 2
    elif case == "owner_only_trial":
        assert set(by_key) == {"user:owner"}
        assert set(state_by_key) == {EVIDENCE_KEY}
        assert state_by_key[EVIDENCE_KEY].waiting is False
        assert state_by_key[EVIDENCE_KEY].priority == 2
    elif case == "owner_only_judge":
        assert set(by_key) == {"user:owner", EVIDENCE_KEY} and not state_by_key
        assert by_key["user:owner"].judge_board_id == judge.board_id
        assert by_key[EVIDENCE_KEY].judge_board_id is None
        assert scores_mock.await_count == 2
        assert marks_mock.await_count == 2
    elif case == "hidden_task":
        assert set(by_key) == {EVIDENCE_KEY}
        assert set(state_by_key) == {"user:owner"}
        assert state_by_key["user:owner"].waiting is False
        assert state_by_key["user:owner"].priority == 1
    elif case == "inactive_owner":
        assert set(by_key) == {EVIDENCE_KEY}
        assert not state_by_key


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["model", "pending_partition", "removed_setup"])
async def test_authorized_answers_model_board_and_pending_partition(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Model setups grant both audiences; pending partitions and removed setups write
    waiting or denied `AnalyzeBoardState` rows."""
    now = datetime.now(UTC)
    owner = User(user_id="owner", role=Role.ADMIN, is_active=True)
    benchmark = CustomBenchmark(
        benchmark_id=uuid4(),
        owner_id=owner.user_id,
        name="Model bench",
        visibility="private",
        published_at=None,
        archived_at=None,
        deletion_started_at=None,
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    model = AnalyzeModelStats(
        board_id=uuid4(),
        settings_id=uuid4(),
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        task_ids=[uuid4()],
        page_trial_ids=[uuid4()],
        named_run_group_ids=[uuid4()],
    )
    requested = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=uuid4(),
        partition_id="v2",
        is_default=False,
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        group_position=0,
    )
    fallback = AnalyzeGroupStats(
        board_id=uuid4(),
        group_id=requested.group_id,
        partition_id="v1",
        is_default=True,
        benchmark_id=benchmark.benchmark_id,
        computed_at=now,
        trial_ids=[uuid4()],
        run_group_ids=[uuid4()],
        group_position=0,
    )
    setup = LeaderboardModelSettings(
        id=model.settings_id,
        custom_benchmark_id=benchmark.benchmark_id,
        kind="benchmark",
        definition={},
    )

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Return group or model row tuples matching the parameterized case."""
        is_model = "analyze_model_stats" in str(statement)
        if case == "pending_partition":
            return [] if is_model else [(requested, benchmark, owner)]
        return [(model, benchmark, owner)] if is_model else []

    async def get(table: Any, key: Any) -> Any:
        """Supply setup/model rows for model cases and None for removed setup."""
        if table is LeaderboardModelSettings and key == model.settings_id:
            return None if case == "removed_setup" else setup
        if table is AnalyzeModelStats and key == model.settings_id:
            return model
        return None

    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = execute
    session.get.side_effect = get
    monkeypatch.setattr(
        analyze_stats, "_hidden_tasks", AsyncMock(return_value=({}, {}))
    )
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", AsyncMock(return_value=True))
    _status_inputs(
        monkeypatch,
        model.board_id if case != "pending_partition" else fallback.board_id,
    )

    if case == "pending_partition":
        owner_stub = SimpleNamespace(definitions=AsyncMock(return_value=[]))
        monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner_stub)
        monkeypatch.setattr(analyze_stats, "saved_groups", lambda _: [requested])
        monkeypatch.setattr(
            analyze_stats, "_saved_families", AsyncMock(return_value=set())
        )
        session.scalars.side_effect = [[], [fallback], [], [fallback], [], [fallback]]
        grants, states = await authorized_analyze_grants.authorized_answers(
            session, [requested.board_id]
        )
        assert not grants
        assert {(s.key, s.priority, s.waiting, s.is_default) for s in states} == {
            ("user:owner", 1, True, False),
            (EVIDENCE_KEY, 2, True, False),
        }
        return

    grants, states = await authorized_analyze_grants.authorized_answers(
        session, [model.board_id]
    )
    if case == "removed_setup":
        assert not grants
        assert {(s.key, s.priority, s.waiting) for s in states} == {
            ("user:owner", 1, False),
            (EVIDENCE_KEY, 2, False),
        }
        return
    assert not states
    assert {(g.key, g.priority, g.settings_id, g.judge_board_id) for g in grants} == {
        ("user:owner", 1, model.settings_id, None),
        (EVIDENCE_KEY, 2, model.settings_id, None),
    }


@pytest.mark.asyncio
async def test_board_inputs_filters_deleting_and_scopes_grant_watches() -> None:
    """`board_inputs` selects non-deleting boards, short-circuits on empty live sets,
    and returns `(inputs, grant_watched)` with scoped owner, share, and org watches."""
    empty_session = AsyncMock(spec=AsyncSession)
    empty_session.scalars.return_value = []
    inputs, watched = await public_analyze_inputs.board_inputs(empty_session, [uuid4()])
    assert inputs == {} and watched == set()
    empty_session.execute.assert_not_awaited()
    live_sql = str(empty_session.scalars.await_args.args[0])
    assert "custom_benchmarks.deletion_started_at IS NULL" in live_sql
    assert "analyze_group_stats" in live_sql and "analyze_model_stats" in live_sql

    pub_board, priv_board, proof_failed_board = uuid4(), uuid4(), uuid4()
    dep_pub, dep_priv, dep_pf = uuid4(), uuid4(), uuid4()
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [pub_board, priv_board, proof_failed_board]
    session.execute.return_value = [
        (pub_board, [pub_board, dep_pub], False),
        (priv_board, [priv_board, dep_priv], True),
        (proof_failed_board, [proof_failed_board, dep_pf], True),
    ]
    inputs, watched = await public_analyze_inputs.board_inputs(
        session, [pub_board, priv_board, proof_failed_board]
    )
    assert inputs == {
        pub_board: {pub_board, dep_pub},
        priv_board: {priv_board, dep_priv},
        proof_failed_board: {proof_failed_board, dep_pf},
    }
    assert watched == {priv_board, proof_failed_board}
    bound_stmt = session.execute.await_args.args[0]
    assert bound_stmt._bindparams["boards"].value == [
        pub_board,
        priv_board,
        proof_failed_board,
    ]
    query_sql = " ".join(public_analyze_inputs._INPUTS.split())
    assert "grant_boards AS (" in query_sql
    assert (
        "FROM public_analyze_states s WHERE s.board_id = b.board_id AND NOT s.waiting"
        in query_sql
    )
    assert "FROM analyze_board_grants g WHERE g.board_id = b.board_id" in query_sql
    assert "FROM analyze_board_states g WHERE g.board_id = b.board_id" in query_sql
    assert "md5('user/' || owner_id)::uuid FROM grant_boards" in query_sql
    assert (
        "md5('bench_share/' || cbt.benchmark_id::text || '/' || g.owner_id)::uuid"
        in query_sql
    )
    assert (
        "md5('bench_share/' || rg.custom_benchmark_id::text || '/' || g.owner_id)::uuid"
        in query_sql
    )
    assert "SELECT board_id, organization_id FROM grant_boards" in query_sql
    assert (
        "SELECT o.board_id, t.organization_id FROM origins o JOIN grant_boards g"
        in query_sql
    )
    assert (
        "SELECT r.board_id, rg.organization_id FROM runs r JOIN grant_boards g"
        in query_sql
    )
    assert (
        "SELECT j.board_id, js.organization_id FROM jobs j JOIN grant_boards g"
        in query_sql
    )
    assert not hasattr(public_analyze_inputs, "public_inputs")


@pytest.mark.asyncio
async def test_seed_missing_authorized_asks_queues_live_untracked_boards() -> None:
    """Startup backfill queues live custom boards lacking both public grants and
    authorized outcomes without touching already-tracked or deleting boards."""
    executed: list[str] = []
    session = AsyncMock(spec=AsyncSession)
    session.execute.side_effect = lambda stmt: executed.append(
        " ".join(str(stmt).split())
    )

    @asynccontextmanager
    async def begin():
        """Yield the mocked session inside a transaction."""
        yield session

    factory = MagicMock(spec=async_sessionmaker, begin=begin)
    await authorized_analyze_grants.seed_missing_authorized_asks(factory)

    assert len(executed) == 1
    sql = executed[0]
    assert sql.startswith("INSERT INTO public_analyze_asks (board_id)")
    assert "analyze_group_stats" in sql and "analyze_model_stats" in sql
    assert "WHERE b.deletion_started_at IS NULL" in sql
    assert "FROM public_analyze_boards p WHERE p.board_id = m.board_id" in sql
    assert "FROM analyze_board_grants g WHERE g.board_id = m.board_id" in sql
    assert "FROM analyze_board_states s WHERE s.board_id = m.board_id" in sql
    assert sql.endswith("ON CONFLICT DO NOTHING")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "private_publish",
        "private_to_public_cleanup",
        "public_proof_failed_reasks_for_watches",
        "owner_changed_prunes_old_key",
        "standing_wait_clamped_per_key",
        "version_mismatch_drops_grant",
        "deleting_cleans_up",
    ],
)
async def test_drain_authorized_grants_lifecycle(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`drain_public_asks` publishes, prunes, clamps waits per `(board_id, key)`, and
    registers owner/org watches before granting proof-failed public boards."""
    now = datetime.now(UTC)
    main, benchmark_id, group_id = uuid4(), uuid4(), uuid4()
    owner_grant = AnalyzeBoardGrant(
        board_id=main,
        key="user:owner",
        priority=1,
        owner_kind="benchmark",
        owner_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        computed_at=now,
        judge_board_id=None,
        judge_computed_at=None,
        status={"building": False},
    )
    admin_grant = AnalyzeBoardGrant(
        board_id=main,
        key=EVIDENCE_KEY,
        priority=2,
        owner_kind="benchmark",
        owner_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        computed_at=now,
        judge_board_id=None,
        judge_computed_at=None,
        status={"building": False},
    )
    pub_answer = PublicAnalyzeBoard(
        board_id=main,
        key=SIGNED_IN_KEY,
        benchmark_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        computed_at=now,
        judge_board_id=None,
        judge_computed_at=None,
        status={"building": False},
    )
    pub_denied = PublicAnalyzeState(
        board_id=main,
        key=SIGNED_IN_KEY,
        benchmark_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        waiting=False,
    )
    wait_states = [
        AnalyzeBoardState(
            board_id=main,
            key="user:owner",
            priority=1,
            owner_kind="benchmark",
            owner_id=benchmark_id,
            settings_id=None,
            group_id=group_id,
            partition_id="v1",
            is_default=True,
            waiting=True,
        ),
        AnalyzeBoardState(
            board_id=main,
            key=EVIDENCE_KEY,
            priority=2,
            owner_kind="benchmark",
            owner_id=benchmark_id,
            settings_id=None,
            group_id=group_id,
            partition_id="v1",
            is_default=True,
            waiting=True,
        ),
    ]
    events: list[str] = []
    writes: list[tuple[str, str, Any, Any]] = []
    snapshot = AsyncMock(spec=AsyncSession)
    publish = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def begin():
        """Yield the read snapshot then the locked writer session."""
        if not events:
            events.append("read")
            yield snapshot
        else:
            events.append("write")
            yield publish

    async def read(statement, *_args):
        """Return one standing ask with watched deps."""
        if isinstance(statement, sa.TextClause):
            return []
        return [(main, 5, 2, [main, benchmark_id])]

    async def write(statement, *args):
        """Simulate the locked publish checks and record every write."""
        if statement.is_select:
            text = str(statement)
            if "pg_advisory_xact_lock" in text:
                events.append("locked")
                return []
            if "public_analyze_asks" in text:
                return [(main, 5, 2)]
            if "FROM public_analyze_boards" in text and "UNION ALL" not in text:
                return []
            if (
                "FROM analyze_board_grants" in text
                and "FROM analyze_board_states" in text
            ):
                return [(main, "user:owner")]
            if "FROM analyze_board_grants" in text:
                if case == "private_to_public_cleanup":
                    return [(main, "user:owner"), (main, EVIDENCE_KEY)]
                if case == "owner_changed_prunes_old_key":
                    return [(main, "user:old_owner"), (main, EVIDENCE_KEY)]
                if case == "deleting_cleans_up":
                    return [(main, "user:owner")]
                return []
            if "FROM analyze_board_states" in text:
                if case == "deleting_cleans_up":
                    return [(main, EVIDENCE_KEY)]
                return []
            stored_ts = (
                datetime(2026, 12, 30, 1, tzinfo=UTC)
                if case == "version_mismatch_drops_grant"
                else now
            )
            return set(
                selected_rows(
                    board_keys._versions([main]),
                    [
                        AnalyzeGroupStats(
                            board_id=main,
                            benchmark_id=benchmark_id,
                            computed_at=stored_ts,
                        )
                    ],
                )
            )
        writes.append(
            (
                statement.__visit_name__,
                statement.table.name,
                args[0] if args else None,
                statement,
            )
        )
        return []

    snapshot.execute.side_effect = read
    publish.execute.side_effect = write
    deps = {} if case == "deleting_cleans_up" else {main: {main, benchmark_id}}
    watched = (
        set()
        if case in {"public_proof_failed_reasks_for_watches", "deleting_cleans_up"}
        else {main}
    )
    monkeypatch.setattr(
        board_keys, "board_inputs", AsyncMock(return_value=(deps, watched))
    )
    if case == "private_to_public_cleanup":
        monkeypatch.setattr(
            board_keys, "public_answers", AsyncMock(return_value=([pub_answer], []))
        )
    elif case == "public_proof_failed_reasks_for_watches":
        monkeypatch.setattr(
            board_keys, "public_answers", AsyncMock(return_value=([], [pub_denied]))
        )
    else:
        monkeypatch.setattr(
            board_keys, "public_answers", AsyncMock(return_value=([], []))
        )
    auth_mock = AsyncMock(
        return_value=([], wait_states)
        if case == "standing_wait_clamped_per_key"
        else ([owner_grant, admin_grant], [])
    )
    monkeypatch.setattr(board_keys, "authorized_answers", auth_mock)
    monkeypatch.setattr(
        board_keys, "_grant_line", SimpleNamespace(info=lambda *_args: None)
    )
    passes: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        board_keys, "_pass_line", SimpleNamespace(info=lambda *a: passes.append(a))
    )
    factory = MagicMock(spec=async_sessionmaker, begin=begin)
    await board_keys.drain_public_asks(factory)

    ops = [(op, table) for op, table, _, _ in writes]
    if case == "private_publish":
        grant_inserts = [
            rows
            for op, t, rows, _ in writes
            if op == "insert" and t == "analyze_board_grants"
        ]
        assert len(grant_inserts) == 1
        assert {(r["key"], r["priority"]) for r in grant_inserts[0]} == {
            ("user:owner", 1),
            (EVIDENCE_KEY, 2),
        }
        assert ops[-1] == ("delete", "public_analyze_asks")
        assert passes[0][2] == 1
    elif case == "private_to_public_cleanup":
        auth_mock.assert_not_awaited()
        assert ("insert", "public_analyze_boards") in ops
        assert ("delete", "analyze_board_grants") in ops
        assert ops[-1] == ("delete", "public_analyze_asks")
    elif case == "public_proof_failed_reasks_for_watches":
        auth_mock.assert_not_awaited()
        assert ("insert", "public_analyze_states") in ops
        assert ("update", "public_analyze_asks") in ops
        assert ("delete", "public_analyze_asks") not in ops
        assert not any(
            t in {"analyze_board_grants", "analyze_board_states"} for _, t in ops
        )
    elif case == "owner_changed_prunes_old_key":
        del_stmt = next(
            stmt
            for op, t, _, stmt in writes
            if op == "delete" and t == "analyze_board_grants"
        )
        assert list(del_stmt.compile().params.values()) == [[main], ["user:old_owner"]]
        assert ("insert", "analyze_board_grants") in ops
    elif case == "standing_wait_clamped_per_key":
        state_inserts = [
            rows
            for op, t, rows, _ in writes
            if op == "insert" and t == "analyze_board_states"
        ]
        assert len(state_inserts) == 1
        assert {r["key"]: r["waiting"] for r in state_inserts[0]} == {
            "user:owner": True,
            EVIDENCE_KEY: False,
        }
    elif case == "version_mismatch_drops_grant":
        assert not ops
    elif case == "deleting_cleans_up":
        assert ("delete", "public_analyze_inputs") in ops
        assert ("delete", "analyze_board_grants") in ops
        assert ("delete", "analyze_board_states") in ops
        assert ops[-1] == ("delete", "public_analyze_asks")


def test_authorized_grants_tables_and_migration_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Migration `create_table`/`create_index` definitions match the ORM tables column
    for column, install/drop all 20 access triggers, and leave backfill to startup."""
    from alembic import op

    migration = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261230_authorized_analyze_board_grants.py"
        )
    )
    executed: list[str] = []
    created_tables: dict[str, tuple[list[tuple[str, bool, bool]], list[str], int]] = {}
    created_indexes: dict[str, list[tuple[str, list[str]]]] = {}
    dropped_tables: list[str] = []

    def record_table(name: str, *items: Any, **_kw: Any) -> None:
        """Capture every column's name, PK, nullability, and FK count."""
        cols = [item for item in items if isinstance(item, sa.Column)]
        fk_count = sum(len(c.foreign_keys) for c in cols)
        created_tables[name] = (
            [(c.name, bool(c.primary_key), bool(c.nullable)) for c in cols],
            [c.name for c in cols if c.primary_key],
            fk_count,
        )

    def record_index(name: str, table: str, columns: list[str], **_kw: Any) -> None:
        """Capture every created index's name, table, and column order."""
        created_indexes.setdefault(table, []).append((name, list(columns)))

    monkeypatch.setattr(op, "execute", executed.append)
    monkeypatch.setattr(op, "create_table", record_table)
    monkeypatch.setattr(op, "create_index", record_index)
    monkeypatch.setattr(op, "drop_table", dropped_tables.append)

    migration["upgrade"]()
    upgrade_sql = "\n".join(executed)

    assert list(created_tables) == [
        "analyze_board_grants",
        "analyze_board_states",
        "public_analyze_archives",
    ]
    for model in (AnalyzeBoardGrant, AnalyzeBoardState, PublicAnalyzeArchive):
        table = model.__table__
        assert isinstance(table, sa.Table)
        orm_cols = [
            (c.name, bool(c.primary_key), bool(c.nullable)) for c in table.columns
        ]
        orm_pk = [c.name for c in table.primary_key.columns]
        orm_indexes = sorted(
            (idx.name, [c.name for c in idx.columns]) for idx in table.indexes
        )
        assert not table.foreign_keys
        mig_cols, mig_pk, mig_fks = created_tables[table.name]
        assert mig_cols == orm_cols
        assert mig_pk == orm_pk
        assert mig_fks == 0
        assert sorted(created_indexes.get(table.name, [])) == orm_indexes

    assert "INSERT INTO public_analyze_asks" not in upgrade_sql.split("END $$")[-1]
    for new_table in (
        "task_shares",
        "custom_benchmark_shares",
        "organization_members",
        "organizations",
        "users",
    ):
        for event in ("INSERT", "UPDATE", "DELETE"):
            expected_trigger = (
                f"CREATE TRIGGER pa_{event.lower()}_{new_table} "
                f"AFTER {event} ON {new_table}"
            )
            assert expected_trigger in upgrade_sql
        assert (
            f"CREATE TRIGGER pa_truncate_{new_table} AFTER TRUNCATE ON {new_table}"
            in upgrade_sql
        )
    settle = " ".join(migration["_SETTLE_AFTER"].split())
    assert settle.count("WHERE cb.deletion_started_at IS NULL") == 2
    assert "g.key LIKE 'member:%'" in settle
    assert "s.key LIKE 'member:%'" in settle
    assert "g.owner_kind = 'benchmark' AND g.owner_id = ANY(archived_ids)" in settle

    executed.clear()
    migration["downgrade"]()
    downgrade_sql = "\n".join(executed)
    assert dropped_tables == [
        "public_analyze_archives",
        "analyze_board_states",
        "analyze_board_grants",
    ]
    for new_table in (
        "task_shares",
        "custom_benchmark_shares",
        "organization_members",
        "organizations",
        "users",
    ):
        for event in ("insert", "update", "delete", "truncate"):
            assert (
                f"DROP TRIGGER pa_{event}_{new_table} ON {new_table}" in downgrade_sql
            )
        assert f"DROP FUNCTION pa_{new_table}()" in downgrade_sql
