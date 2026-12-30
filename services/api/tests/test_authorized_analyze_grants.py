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
from sqlglot import exp

from ge_api.db.tables import (
    AnalyzeBoardGrant,
    AnalyzeBoardState,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    CustomBenchmark,
    LeaderboardGroup,
    LeaderboardModelSettings,
    Organization,
    PublicAnalyzeArchive,
    PublicAnalyzeBoard,
    PublicAnalyzeState,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import (
    analyze_stats,
    authorized_analyze_grants,
    board_keys,
    observability,
    public_analyze_inputs,
    run_group_visibility,
)
from ge_api.services.run_visibility import EVIDENCE_KEY, MEMBER_KEY
from ge_api.services.task_access import AudiencePrincipal, benchmark_grant
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import OrganizationKind, Role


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
        "both",
        "archived_share",
        "member",
        "hidden_for_share",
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
        organization_id=uuid4(),
        visibility="public" if case == "public_proof_failed" else "private",
        published_at=now if case == "public_proof_failed" else None,
        archived_at=now if case in {"archived", "archived_share"} else None,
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

    org = Organization(
        organization_id=benchmark.organization_id,
        kind=OrganizationKind.SHARED,
        created_by=owner.user_id,
        name="Team",
    )
    share = CustomBenchmarkShare(
        benchmark_id=benchmark.benchmark_id,
        user_id="reader",
        granted_by=owner.user_id,
        can_edit=False,
    )
    stored: list[Any] = [benchmark, org]
    if case not in {"both", "archived_share", "member", "hidden_for_share"}:
        org.kind = OrganizationKind.PERSONAL
    elif case != "member":
        stored.append(share)

    async def execute(statement: Any) -> list[tuple[Any, ...]]:
        """Select audiences from the benchmark and its sharing records."""
        columns = statement.column_descriptions
        if columns[0]["expr"] is not AnalyzeGroupStats:
            return []
        flags = [c["expr"] for c in columns[3:]]
        return [
            (main, row, owner, *values)
            for row, *values in selected_rows(
                sa.select(CustomBenchmark, *flags), stored
            )
        ]

    async def hidden(_session, principal, ids, benchmark_id=None):
        """Withhold the board from a viewer who needs aliases."""
        if case == "hidden_for_share" and getattr(
            principal, "granted_benchmark_id", None
        ):
            return {"org/secret": "hidden task 1"}, {}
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
    families_mock = AsyncMock(return_value=set())
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner_stub)
    monkeypatch.setattr(analyze_stats, "saved_groups", lambda _: [main])
    monkeypatch.setattr(analyze_stats, "_saved_families", families_mock)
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
    if case in {"both", "archived_share", "member", "hidden_for_share"}:
        expected = {"user:owner": 1, EVIDENCE_KEY: 2}
        share_key = f"bench:{benchmark.benchmark_id}"
        if case in {"both", "archived_share"}:
            expected[share_key] = 3
        if case != "archived_share":
            expected[f"org_member:{benchmark.organization_id}"] = 4
        assert {key: item.priority for key, item in by_key.items()} == expected
        assert [(s.key, s.priority, s.waiting) for s in states] == (
            [(share_key, 3, False)] if case == "hidden_for_share" else []
        )
        assert scores_mock.await_count == 1
        return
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
        # Viewer-independent selection and families run once across both audiences.
        assert owner_stub.definitions.await_count == 1
        assert session.get.await_count == 1
        assert families_mock.await_count == 1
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
@pytest.mark.parametrize(
    "case",
    [
        "model",
        "shared_model",
        "pending_partition",
        "pending_partition_unauthorized",
        "removed_setup",
    ],
)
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
        organization_id=uuid4(),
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
        text = str(statement)
        if case.startswith("pending_partition"):
            return (
                [(requested, benchmark, owner, False, False)]
                if "analyze_group_stats" in text
                else []
            )
        shared = case == "shared_model"
        return (
            [(model, benchmark, owner, shared, shared)]
            if "analyze_model_stats" in text
            else []
        )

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
    monkeypatch.setattr(
        analyze_stats,
        "viewer_reads_all",
        AsyncMock(
            side_effect=lambda _s, p, *_a: (
                p.user_id == owner.user_id
                if case == "pending_partition_unauthorized"
                else True
            )
        ),
    )
    _status_inputs(
        monkeypatch,
        model.board_id
        if not case.startswith("pending_partition")
        else fallback.board_id,
    )

    if case.startswith("pending_partition"):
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
        expected_admin_wait = case == "pending_partition"
        assert {(s.key, s.priority, s.waiting, s.is_default) for s in states} == {
            ("user:owner", 1, True, False),
            (EVIDENCE_KEY, 2, expected_admin_wait, False),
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
    expected = {
        ("user:owner", 1, model.settings_id, None),
        (EVIDENCE_KEY, 2, model.settings_id, None),
    }
    if case == "shared_model":
        expected.update(
            {
                (f"bench:{benchmark.benchmark_id}", 3, model.settings_id, None),
                (f"org_member:{benchmark.organization_id}", 4, model.settings_id, None),
            }
        )
    assert {
        (g.key, g.priority, g.settings_id, g.judge_board_id) for g in grants
    } == expected


def test_stand_in_read_share_is_exact_and_never_grants_edit() -> None:
    """A stand-in reads its own benchmark and cannot edit either benchmark."""
    target, other = uuid4(), uuid4()
    viewer = AudiencePrincipal(
        user_id=f"stand-in:{uuid4()}",
        role=Role.CONTRIBUTOR,
        granted_benchmark_id=target,
    )
    rows = [CustomBenchmark(benchmark_id=bid) for bid in (target, other)]
    bid = CustomBenchmark.benchmark_id
    assert selected_rows(sa.select(bid).where(benchmark_grant(viewer, bid)), rows) == [
        (target,)
    ]
    assert not selected_rows(
        sa.select(bid).where(benchmark_grant(viewer, bid, edit=True)), rows
    )


@pytest.mark.parametrize("scope", ["granted_benchmark_id", "member_organization_id"])
@pytest.mark.parametrize("report", [False, True])
async def test_stand_in_scope_is_bound_per_trial_or_report_read(
    scope: str, report: bool
) -> None:
    """Cached report and trial checks use the current audience and keep no ids."""
    session = AsyncMock(spec=AsyncSession)
    trial = uuid4()
    session.scalars.return_value = [trial]
    session.scalar.return_value = False
    session.execute.return_value = MagicMock()
    statements = []
    for target in (uuid4(), uuid4()):
        viewer = AudiencePrincipal(
            user_id=f"stand-in:{uuid4()}",
            role=Role.CONTRIBUTOR,
            granted_benchmark_id=target if scope == "granted_benchmark_id" else None,
            member_organization_id=target
            if scope == "member_organization_id"
            else None,
        )
        if report:
            await run_group_visibility.shared_analysis_grants(
                session,
                viewer,
                analysis_ids=[uuid4()],
                group_ids=[uuid4()],
                job_ids=[uuid4()],
            )
            statement, values = session.execute.await_args.args
        else:
            await observability.authorize_trial_set(session, viewer, frozenset({trial}))
            statement, values = session.scalar.await_args.args
        statements.append(statement)
        assert values[scope] == target
        assert values["viewer_id"] == viewer.user_id
    assert statements[0] is statements[1]
    params = statements[0].compile().params
    assert params[scope] is None
    assert params["viewer_id"] is None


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


def _eval_pg_expr(node: Any, env: dict[str, Any]) -> Any:
    """Evaluate a parsed Postgres boolean AST expression against *env* bindings."""

    if isinstance(node, exp.Paren):
        return _eval_pg_expr(node.this, env)
    if isinstance(node, exp.Alias):
        return _eval_pg_expr(node.this, env)
    if isinstance(node, exp.Not):
        return not bool(_eval_pg_expr(node.this, env))
    if isinstance(node, exp.And):
        return bool(_eval_pg_expr(node.this, env)) and bool(
            _eval_pg_expr(node.expression, env)
        )
    if isinstance(node, exp.Or):
        return bool(_eval_pg_expr(node.this, env)) or bool(
            _eval_pg_expr(node.expression, env)
        )
    if isinstance(node, exp.EQ):
        left = _eval_pg_expr(node.this, env)
        if isinstance(node.expression, exp.Any):
            rhs = _eval_pg_expr(node.expression.this, env)
            return left in rhs
        return left == _eval_pg_expr(node.expression, env)
    if isinstance(node, exp.Like):
        text = str(_eval_pg_expr(node.this, env))
        pattern = str(_eval_pg_expr(node.expression, env))
        assert pattern.endswith("%") and "%" not in pattern[:-1]
        return text.startswith(pattern[:-1])
    if isinstance(node, exp.Column):
        qual = f"{node.table}.{node.name}" if node.table else node.name
        if qual in env:
            return env[qual]
        return env[node.name]
    if isinstance(node, exp.Literal):
        return node.this
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    raise AssertionError(f"Unsupported AST node: {type(node).__name__} ({node.sql()})")


def _parse_settle_ctes(settle_fn_sql: str) -> dict[str, Any]:
    """Extract and parse the main `WITH affected AS (...)` DML CTEs with `sqlglot`."""
    import sqlglot

    start = settle_fn_sql.index("WITH affected AS (")
    end = settle_fn_sql.rindex("RETURN NULL;")
    # PG 18's `RETURNING WITH (OLD AS was)` is outside sqlglot's PG grammar.
    body = (
        settle_fn_sql[start:end]
        .strip()
        .rstrip(";")
        .replace("RETURNING WITH (OLD AS was)", "RETURNING")
    )
    stmt = sqlglot.parse_one(body, read="postgres")
    return {cte.alias: cte.this for cte in stmt.find_all(exp.CTE)}


def _eval_settle_outcomes(
    ctes: dict[str, Any],
    *,
    withdraw: bool,
    rebuilt: bool,
    archived: bool,
    archived_ids: set[str],
    row: dict[str, Any],
) -> tuple[bool, bool]:
    """Evaluate `closed_grants` delete & swap-to-wait predicates from parsed AST."""

    closed_grants = ctes["closed_grants"]
    where_node = closed_grants.args["where"].this
    returning_node = closed_grants.args["returning"]
    withdraw_alias = next(
        expr
        for expr in returning_node.expressions
        if isinstance(expr, exp.Alias) and expr.alias == "withdraw"
    )
    grant_waits = ctes["grant_waits"]
    wait_where = grant_waits.find(exp.Select).args["where"].this
    env = {
        "b.board_id": row["board_id"],
        "g.board_id": row["board_id"],
        "t.board_id": row["board_id"],
        "g.key": row["key"],
        "g.owner_kind": row["owner_kind"],
        "g.owner_id": row["owner_id"],
        "t.withdraw": withdraw,
        "t.rebuilt": rebuilt,
        "t.archived": archived,
        "archived_ids": archived_ids,
    }
    deleted = bool(_eval_pg_expr(where_node, env))
    if not deleted:
        return False, False
    row_withdraw = bool(_eval_pg_expr(withdraw_alias, env))
    swapped_to_wait = bool(_eval_pg_expr(wait_where, {"withdraw": row_withdraw}))
    return deleted, swapped_to_wait


@pytest.mark.parametrize("historical", [True, False])
def test_settle_selective_archive_ast_outcomes(
    monkeypatch: pytest.MonkeyPatch, historical: bool
) -> None:
    """Exercise both member prefixes on archive and rebuild."""
    from alembic import op

    if historical:
        migration = run_path(
            str(
                Path(__file__).parents[1]
                / "migrations/versions/20261230_authorized_analyze_board_grants.py"
            )
        )
        settle_sql = migration["_SETTLE_AFTER"]
    else:
        migration = run_path(
            str(
                Path(__file__).parents[1]
                / "migrations/versions/20261230_shared_analyze_grants.py"
            )
        )
        installed: list[str] = []
        monkeypatch.setattr(op, "execute", installed.append)
        migration["upgrade"]()
        (settle_sql,) = installed
    ctes = _parse_settle_ctes(settle_sql)

    # Verify both board-discovery arms filter `cb.deletion_started_at IS NULL`.
    affected = ctes["affected"]
    is_nulls = [
        node
        for node in affected.find_all(exp.Is)
        if isinstance(node.this, exp.Column)
        and node.this.table == "cb"
        and node.this.name == "deletion_started_at"
        and isinstance(node.expression, exp.Null)
    ]
    assert len(is_nulls) == 2

    bench_a, bench_other = "bench-a", "bench-other"
    rows = {
        "own_owner": {
            "board_id": "b1",
            "key": "user:owner",
            "owner_kind": "benchmark",
            "owner_id": bench_a,
        },
        "own_share": {
            "board_id": "b1",
            "key": f"bench:{bench_a}",
            "owner_kind": "benchmark",
            "owner_id": bench_a,
        },
        "own_admin": {
            "board_id": "b1",
            "key": EVIDENCE_KEY,
            "owner_kind": "benchmark",
            "owner_id": bench_a,
        },
        "own_member": {
            "board_id": "b1",
            "key": "member:org-1" if historical else f"{MEMBER_KEY}{uuid4()}",
            "owner_kind": "benchmark",
            "owner_id": bench_a,
        },
        "cross_watcher": {
            "board_id": "b2",
            "key": "user:other",
            "owner_kind": "benchmark",
            "owner_id": bench_other,
        },
    }
    cases = [
        # (flags, expected {row_name: (deleted, swapped_to_wait)})
        (
            {"withdraw": False, "rebuilt": False, "archived": True},
            {
                "own_owner": (False, False),
                "own_share": (False, False),
                "own_admin": (False, False),
                "own_member": (True, False),
                "cross_watcher": (True, False),
            },
        ),
        (
            {"withdraw": False, "rebuilt": True, "archived": True},
            {
                "own_owner": (True, True),
                "own_share": (True, True),
                "own_admin": (True, True),
                "own_member": (True, False),
                "cross_watcher": (True, False),
            },
        ),
        (
            {"withdraw": False, "rebuilt": True, "archived": False},
            {name: (True, True) for name in rows},
        ),
        (
            {"withdraw": True, "rebuilt": False, "archived": False},
            {name: (True, False) for name in rows},
        ),
        (
            {"withdraw": True, "rebuilt": True, "archived": True},
            {name: (True, False) for name in rows},
        ),
    ]
    for flags, expected in cases:
        for name, row in rows.items():
            got = _eval_settle_outcomes(ctes, archived_ids={bench_a}, row=row, **flags)
            assert got == expected[name], (flags, name, got, expected[name])

    # Evaluate `stale_grant_states` on waiting vs non-waiting state rows under archive.
    stale_where = ctes["stale_grant_states"].args["where"].this
    for name, waiting, expect_deleted in (
        ("own_owner", True, False),
        ("own_admin", True, False),
        ("own_admin", False, True),
        ("own_member", True, True),
        ("cross_watcher", True, True),
    ):
        row = rows[name]
        got_del = bool(
            _eval_pg_expr(
                stale_where,
                {
                    "s.board_id": row["board_id"],
                    "t.board_id": row["board_id"],
                    "s.key": row["key"],
                    "s.owner_kind": row["owner_kind"],
                    "s.owner_id": row["owner_id"],
                    "s.waiting": waiting,
                    "t.withdraw": False,
                    "t.archived": True,
                    "archived_ids": {bench_a},
                },
            )
        )
        assert got_del is expect_deleted, (name, waiting, got_del)

    # Evaluate `closed` (public_analyze_boards): archive always withdraws with no wait.
    pub_where = ctes["closed"].args["where"].this
    pub_ret = next(
        e
        for e in ctes["closed"].args["returning"].expressions
        if isinstance(e, exp.Alias) and e.alias == "withdraw"
    )
    pub_env = {
        "b.board_id": "b1",
        "t.board_id": "b1",
        "t.withdraw": False,
        "t.rebuilt": False,
        "t.archived": True,
    }
    assert _eval_pg_expr(pub_where, pub_env) is True
    assert _eval_pg_expr(pub_ret, pub_env) is True

    # Mutant check: inverting `OR NOT (` -> `OR (` breaks own-board retention and
    # cross-benchmark withdrawal under archive-only updates.
    mutant_sql = settle_sql.replace("OR NOT (", "OR (")
    assert mutant_sql != settle_sql
    mutant_ctes = _parse_settle_ctes(mutant_sql)
    assert _eval_settle_outcomes(
        mutant_ctes,
        withdraw=False,
        rebuilt=False,
        archived=True,
        archived_ids={bench_a},
        row=rows["own_owner"],
    ) == (True, False)
    assert _eval_settle_outcomes(
        mutant_ctes,
        withdraw=False,
        rebuilt=False,
        archived=True,
        archived_ids={bench_a},
        row=rows["cross_watcher"],
    ) == (False, False)


@pytest.mark.asyncio
async def test_drain_multipass_state_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise multi-pass `drain_public_asks` state transitions over persistent fake
    tables: 3-pass proof-failure handoff + idle Pass 4, promotion, and wait restore."""
    now = datetime.now(UTC)
    board_id, benchmark_id, group_id = uuid4(), uuid4(), uuid4()
    owner_watch = uuid4()
    base_deps = {board_id, benchmark_id}
    gen_seq = 1

    store: dict[str, Any] = {
        "asks": {board_id: 1},
        "access": {board_id: 1},
        "inputs": {board_id: set(base_deps)},
        "public_boards": {},
        "public_states": {},
        "grants": {},
        "grant_states": {},
        "is_public": True,
        "public_passes": False,
    }

    owner_grant = AnalyzeBoardGrant(
        board_id=board_id,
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
    admin_denied = AnalyzeBoardState(
        board_id=board_id,
        key=EVIDENCE_KEY,
        priority=2,
        owner_kind="benchmark",
        owner_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        waiting=False,
    )
    pub_grant = PublicAnalyzeBoard(
        board_id=board_id,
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
        board_id=board_id,
        key=SIGNED_IN_KEY,
        benchmark_id=benchmark_id,
        settings_id=None,
        group_id=group_id,
        partition_id="v1",
        is_default=True,
        waiting=False,
    )

    def _in_grant_boards(b: Any) -> bool:
        """Mirror `public_analyze_inputs._INPUTS`'s `grant_boards` predicate."""
        if not store["is_public"]:
            return True
        ps = store["public_states"].get(b)
        if ps is not None and not ps["waiting"]:
            return True
        return any(k[0] == b for k in store["grants"]) or any(
            k[0] == b for k in store["grant_states"]
        )

    async def fake_board_inputs(_session: Any, ids: Any) -> tuple[dict, set]:
        """Return base deps plus `owner_watch` when board enters `grant_boards`."""
        out: dict[Any, set[Any]] = {}
        watched: set[Any] = set()
        for b in ids:
            deps = set(base_deps)
            if _in_grant_boards(b):
                deps.add(owner_watch)
                watched.add(b)
            out[b] = deps
        return out, watched

    async def fake_public_answers(_session: Any, ids: Any) -> tuple[list, list]:
        """Return public grant or denied state according to scenario mode."""
        if not store["is_public"] or board_id not in ids:
            return [], []
        return ([pub_grant], []) if store["public_passes"] else ([], [pub_denied])

    auth_calls: list[set[Any]] = []

    async def fake_authorized_answers(_session: Any, ids: Any) -> tuple[list, list]:
        """Record each authorized calculation and return owner grant + admin denial."""
        auth_calls.append(set(ids))
        return [owner_grant], [admin_denied]

    class _FakeSession:
        """Minimal stateful session applying `drain_public_asks` reads and writes."""

        def __init__(self) -> None:
            """Default to writer; `REPEATABLE READ READ ONLY` marks the snapshot."""
            self.reader = False

        async def execute(self, statement: Any, *args: Any) -> Any:
            """Dispatch SELECT / INSERT / UPDATE / DELETE against *store*."""
            nonlocal gen_seq
            if isinstance(statement, sa.TextClause):
                if "REPEATABLE READ READ ONLY" in str(statement):
                    self.reader = True
                return []
            text = str(statement)
            if statement.is_select:
                if "pg_advisory_xact_lock" in text:
                    return []
                if self.reader:
                    return [
                        (
                            b,
                            gen,
                            store["access"].get(b),
                            list(store["inputs"].get(b, set())),
                        )
                        for b, gen in store["asks"].items()
                    ]
                if "FROM public_analyze_asks" in text:
                    return [
                        (b, gen, store["access"].get(b))
                        for b, gen in store["asks"].items()
                    ]
                if "FROM public_analyze_boards" in text and "UNION ALL" not in text:
                    return [(b,) for b in store["public_boards"]]
                if (
                    "FROM analyze_board_grants" in text
                    and "FROM analyze_board_states" in text
                ):
                    return [
                        *store["grants"].keys(),
                        *(k for k, v in store["grant_states"].items() if v["waiting"]),
                    ]
                if "FROM analyze_board_grants" in text:
                    return list(store["grants"].keys())
                if "FROM analyze_board_states" in text:
                    return list(store["grant_states"].keys())
                return [(board_id, now, None, None)]
            op_name = statement.__visit_name__
            tbl = statement.table.name
            params = list(statement.compile().params.values())
            if op_name == "insert":
                if tbl == "public_analyze_inputs":
                    for src, b in zip(params[0], params[1], strict=True):
                        store["inputs"].setdefault(b, set()).add(src)
                elif tbl == "public_analyze_boards":
                    for r in args[0]:
                        store["public_boards"][r["board_id"]] = dict(r)
                elif tbl == "public_analyze_states":
                    for r in args[0]:
                        store["public_states"][r["board_id"]] = dict(r)
                elif tbl == "analyze_board_grants":
                    for r in args[0]:
                        store["grants"][(r["board_id"], r["key"])] = dict(r)
                elif tbl == "analyze_board_states":
                    for r in args[0]:
                        store["grant_states"][(r["board_id"], r["key"])] = dict(r)
            elif op_name == "update" and tbl == "public_analyze_asks":
                for b in params[0]:
                    gen_seq += 1
                    store["asks"][b] = gen_seq
            elif op_name == "delete":
                if tbl == "public_analyze_asks":
                    for b in params[0]:
                        store["asks"].pop(b, None)
                elif tbl == "public_analyze_boards":
                    for b in params[0]:
                        store["public_boards"].pop(b, None)
                elif tbl == "public_analyze_states":
                    for b in params[0]:
                        store["public_states"].pop(b, None)
                elif tbl == "analyze_board_grants":
                    for b, k in zip(params[0], params[1], strict=True):
                        store["grants"].pop((b, k), None)
                elif tbl == "analyze_board_states":
                    for b, k in zip(params[0], params[1], strict=True):
                        store["grant_states"].pop((b, k), None)
                elif tbl == "public_analyze_inputs":
                    if len(params) == 1:
                        for b in params[0]:
                            store["inputs"].pop(b, None)
                    else:
                        for src, b in zip(params[0], params[1], strict=True):
                            store["inputs"].get(b, set()).discard(src)
            return []

    @asynccontextmanager
    async def begin():
        """Yield a fresh session that detects snapshot vs locked writer mode."""
        yield _FakeSession()

    monkeypatch.setattr(board_keys, "board_inputs", fake_board_inputs)
    monkeypatch.setattr(board_keys, "public_answers", fake_public_answers)
    monkeypatch.setattr(board_keys, "authorized_answers", fake_authorized_answers)
    monkeypatch.setattr(
        board_keys, "_grant_line", SimpleNamespace(info=lambda *_a: None)
    )
    monkeypatch.setattr(
        board_keys, "_pass_line", SimpleNamespace(info=lambda *_a: None)
    )
    factory = MagicMock(spec=async_sessionmaker, begin=begin)

    # 1. Live-public proof failure: Pass 1 denies & reasks -> Pass 2 adds watches ->
    # Pass 3 writes owner grant + admin denial & clears ask -> Pass 4 idles.
    assert await board_keys.drain_public_asks(factory) == (True, False)
    assert store["public_states"][board_id]["waiting"] is False
    assert board_id in store["asks"] and owner_watch not in store["inputs"][board_id]
    assert not auth_calls and not store["grants"]

    assert await board_keys.drain_public_asks(factory) == (True, False)
    assert owner_watch in store["inputs"][board_id]
    assert board_id in store["asks"]
    assert not auth_calls and not store["grants"]

    assert await board_keys.drain_public_asks(factory) == (True, False)
    assert auth_calls == [{board_id}]
    assert set(store["grants"]) == {(board_id, "user:owner")}
    assert set(store["grant_states"]) == {(board_id, EVIDENCE_KEY)}
    assert not store["asks"]

    assert await board_keys.drain_public_asks(factory) == (False, False)

    # 2. Promotion to live public: clears authorized grants/states and writes public.
    store["public_passes"] = True
    gen_seq += 1
    store["asks"][board_id] = gen_seq
    assert await board_keys.drain_public_asks(factory) == (True, False)
    assert board_id in store["public_boards"]
    assert (
        not store["public_states"] and not store["grants"] and not store["grant_states"]
    )
    assert not store["asks"]
    assert await board_keys.drain_public_asks(factory) == (False, False)

    # 3. Rebuild wait -> restore on private benchmark: clears waiting state and grants.
    store["is_public"] = False
    store["public_boards"].clear()
    store["grant_states"][(board_id, "user:owner")] = {"waiting": True}
    store["inputs"][board_id] = base_deps | {owner_watch}
    gen_seq += 1
    store["asks"][board_id] = gen_seq
    assert await board_keys.drain_public_asks(factory) == (True, False)
    assert set(store["grants"]) == {(board_id, "user:owner")}
    assert set(store["grant_states"]) == {(board_id, EVIDENCE_KEY)}
    assert not store["asks"]
    assert await board_keys.drain_public_asks(factory) == (False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "public_group",
        "custom_group",
        "custom_group_inactive",
        "public_group_signed_in_hidden_task",
        "public_setup_task_visibility",
        "custom_setup",
    ],
)
async def test_authorized_answers_computes_dataset_group_and_setup_grants(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dataset boards emit `owner_kind='dataset'` grants: admin (2) + signed-in (5)
    for public groups/setups and creator (1) alone for custom groups/setups."""
    now = datetime.now(UTC)
    dataset_id, group_id, setup_id = uuid4(), uuid4(), uuid4()
    board_id, judge_id, trial_id, task_id = uuid4(), uuid4(), uuid4(), uuid4()
    creator = User(
        user_id="creator",
        role=Role.CONTRIBUTOR,
        is_active=case != "custom_group_inactive",
    )
    is_setup = case in {"public_setup_task_visibility", "custom_setup"}
    is_custom = case in {"custom_group", "custom_group_inactive", "custom_setup"}
    kind = "custom" if is_custom else "public"
    group_row = LeaderboardGroup(
        id=uuid4(),
        group_id=group_id,
        dataset_id=dataset_id,
        kind=kind,
        created_by=creator.user_id if is_custom else None,
        position=0,
        definition={
            "name": "Dataset group",
            "task_families": {str(task_id): ["o", "n"]},
        },
    )
    setup_row = LeaderboardModelSettings(
        id=setup_id,
        dataset_id=dataset_id,
        kind=kind,
        created_by=creator.user_id if is_custom else None,
        definition={"groups": []},
    )
    board_row: Any = (
        AnalyzeDatasetModelStats(
            settings_id=setup_id,
            dataset_id=dataset_id,
            board_id=board_id,
            trial_ids=[trial_id],
            run_group_ids=[],
            task_ids=[task_id],
            computed_at=now,
        )
        if is_setup
        else AnalyzeDatasetStats(
            dataset_id=dataset_id,
            group_id=group_id,
            partition_id="",
            board_id=board_id,
            trial_ids=[trial_id],
            run_group_ids=[],
            task_ids=[task_id],
            computed_at=now,
        )
    )
    judge_row = AnalyzeDatasetJudgeStats(
        dataset_id=dataset_id,
        board_id=judge_id,
        trial_ids=[trial_id],
        run_group_ids=[],
        computed_at=now,
    )

    async def execute(statement: Any, *_args: Any) -> Any:
        """Return only the active dataset group or model setup row."""
        text = str(statement)
        if "FROM analyze_dataset_stats" in text and not is_setup:
            return [(board_row, group_row, creator if is_custom else None)]
        if "FROM analyze_dataset_model_stats" in text and is_setup:
            return [(board_row, setup_row, creator if is_custom else None)]
        return []

    async def get_row(table: Any, key: Any) -> Any:
        """Return the dataset judge row for group reads."""
        if table is AnalyzeDatasetJudgeStats and key == dataset_id:
            return judge_row
        return None

    async def fake_readable_group(_s: Any, ds: Any, viewer: Any, gid: Any) -> Any:
        """Mirror `readable_group` access: public for all, custom for creator only."""
        if ds != dataset_id or gid != group_id:
            return None
        if group_row.kind == "public" or group_row.created_by == viewer.user_id:
            return group_row
        return None

    async def fake_hidden(_s: Any, viewer: Any, _trials: Any, held: Any) -> Any:
        """Simulate a task hidden from non-admin signed-in readers."""
        assert held is None
        if case == "public_group_signed_in_hidden_task" and not viewer.is_admin:
            return ({task_id: "hidden task 1"}, {})
        return ({}, {})

    async def fake_every_task(_s: Any, viewer: Any, _tasks: Any) -> bool:
        """Simulate a selected setup task visible only to admins."""
        return not (case == "public_setup_task_visibility" and not viewer.is_admin)

    _status_inputs(monkeypatch, board_id)
    monkeypatch.setattr(analyze_stats, "readable_group", fake_readable_group)
    monkeypatch.setattr(
        analyze_stats,
        "_partition_rows",
        AsyncMock(return_value=([board_row], False)),
    )
    monkeypatch.setattr(
        analyze_stats, "trial_set_readable", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(analyze_stats, "_hidden_tasks", fake_hidden)
    monkeypatch.setattr(analyze_stats, "viewer_sees_every_task", fake_every_task)
    intrinsic = AsyncMock(wraps=analyze_stats._intrinsic_status)
    monkeypatch.setattr(analyze_stats, "_intrinsic_status", intrinsic)
    session = MagicMock(spec=AsyncSession)
    session.execute = AsyncMock(side_effect=execute)
    session.get = AsyncMock(side_effect=get_row)
    session.scalars = AsyncMock(return_value=[task_id])

    grants, states = await authorized_analyze_grants.authorized_answers(
        session, [board_id]
    )
    if case == "public_group":
        assert {
            (g.key, g.priority, g.owner_kind, g.owner_id, g.is_default) for g in grants
        } == {
            (EVIDENCE_KEY, 2, "dataset", dataset_id, True),
            (SIGNED_IN_KEY, 5, "dataset", dataset_id, True),
        }
        assert all(g.judge_board_id == judge_id for g in grants)
        assert not states
        assert intrinsic.await_count == 1
    elif case == "custom_group":
        assert [
            (g.key, g.priority, g.owner_kind, g.owner_id, g.is_default) for g in grants
        ] == [("user:creator", 1, "dataset", dataset_id, True)]
        assert not states
    elif case == "custom_group_inactive":
        assert not grants and not states
    elif case == "public_group_signed_in_hidden_task":
        assert [(g.key, g.priority) for g in grants] == [(EVIDENCE_KEY, 2)]
        assert [(s.key, s.priority, s.waiting, s.owner_kind) for s in states] == [
            (SIGNED_IN_KEY, 5, False, "dataset")
        ]
    elif case == "public_setup_task_visibility":
        assert [(g.key, g.priority, g.settings_id, g.is_default) for g in grants] == [
            (EVIDENCE_KEY, 2, setup_id, False)
        ]
        assert [(s.key, s.priority, s.settings_id, s.waiting) for s in states] == [
            (SIGNED_IN_KEY, 5, setup_id, False)
        ]
    elif case == "custom_setup":
        assert [(g.key, g.priority, g.owner_kind, g.settings_id) for g in grants] == [
            ("user:creator", 1, "dataset", setup_id)
        ]
        assert not states


@pytest.mark.asyncio
async def test_dataset_authorized_answers_judge_drop_auto_and_orphan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dataset grants drop unreadable judge pairings, serve automatic groups without a
    saved row, and emit nothing for orphaned boards of deleted non-automatic groups."""
    from ge_api.services.dataset_groups import automatic_group_id

    now = datetime.now(UTC)
    dataset_id = uuid4()
    auto_group_id = automatic_group_id(dataset_id)
    orphan_group_id = uuid4()
    auto_board_id, orphan_board_id = uuid4(), uuid4()
    judge_id = uuid4()
    main_trial, judge_trial, task_id = uuid4(), uuid4(), uuid4()
    auto_row = AnalyzeDatasetStats(
        dataset_id=dataset_id,
        group_id=auto_group_id,
        partition_id="",
        board_id=auto_board_id,
        trial_ids=[main_trial],
        run_group_ids=[],
        task_ids=[task_id],
        computed_at=now,
    )
    orphan_row = AnalyzeDatasetStats(
        dataset_id=dataset_id,
        group_id=orphan_group_id,
        partition_id="",
        board_id=orphan_board_id,
        trial_ids=[main_trial],
        run_group_ids=[],
        task_ids=[task_id],
        computed_at=now,
    )
    judge_row = AnalyzeDatasetJudgeStats(
        dataset_id=dataset_id,
        board_id=judge_id,
        trial_ids=[judge_trial],
        run_group_ids=[],
        computed_at=now,
    )
    auto_group = LeaderboardGroup(
        id=uuid4(),
        group_id=auto_group_id,
        dataset_id=dataset_id,
        kind="public",
        system_key="automatic",
        created_by=None,
        position=-1,
        definition={"name": "All runs", "task_families": {str(task_id): ["o", "n"]}},
    )

    async def execute(statement: Any, *_args: Any) -> Any:
        """Return both the unpersisted automatic group board and an orphaned board."""
        if "FROM analyze_dataset_stats" in str(statement):
            return [(auto_row, None, None), (orphan_row, None, None)]
        return []

    async def fake_trial_set_readable(_s: Any, viewer: Any, trials: Any) -> bool:
        """Hide judge_trial from signed-in viewers while keeping main_trial readable."""
        return viewer.is_admin or judge_trial not in trials

    _status_inputs(monkeypatch, auto_board_id)
    monkeypatch.setattr(
        analyze_stats,
        "readable_group",
        AsyncMock(return_value=auto_group),
    )
    monkeypatch.setattr(
        analyze_stats,
        "_partition_rows",
        AsyncMock(return_value=([auto_row], False)),
    )
    monkeypatch.setattr(analyze_stats, "trial_set_readable", fake_trial_set_readable)
    monkeypatch.setattr(
        analyze_stats, "_hidden_tasks", AsyncMock(return_value=({}, {}))
    )
    session = MagicMock(spec=AsyncSession)
    session.execute = AsyncMock(side_effect=execute)
    session.get = AsyncMock(return_value=judge_row)
    session.scalars = AsyncMock(return_value=[task_id])

    grants, states = await authorized_analyze_grants.authorized_answers(
        session, [auto_board_id, orphan_board_id]
    )
    assert not states
    by_key = {g.key: g for g in grants}
    assert set(by_key) == {EVIDENCE_KEY, SIGNED_IN_KEY}
    assert by_key[EVIDENCE_KEY].board_id == auto_board_id
    assert by_key[EVIDENCE_KEY].judge_board_id == judge_id
    assert by_key[SIGNED_IN_KEY].judge_board_id is None


def test_dataset_migration_triggers_discovery_seed_and_downgrade_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dataset migration installs rebuild triggers, scopes group invalidation per
    dataset group, adds dataset discovery in pass five, seeds asks, and downgrades."""
    from alembic import op

    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261230_dataset_analyze_board_grants.py"
    )
    mod = run_path(str(path))
    up_sql: list[str] = []
    monkeypatch.setattr(op, "execute", up_sql.append)
    mod["upgrade"]()
    joined_up = "\n".join(up_sql)
    assert "SET LOCAL lock_timeout = '2s'" in up_sql[0]
    for table in (
        "analyze_dataset_stats",
        "analyze_dataset_judge_stats",
        "analyze_dataset_model_stats",
    ):
        assert f"CREATE OR REPLACE FUNCTION pa_{table}()" in joined_up
        for ev in ("insert", "delete", "update", "truncate"):
            assert f"CREATE TRIGGER pa_{ev}_{table} " in joined_up
    lg_fn = next(s for s in up_sql if "FUNCTION pa_leaderboard_groups()" in s)
    assert (
        "CASE WHEN dataset_id IS NOT NULL "
        "THEN md5(dataset_id::text || '/' || group_id::text)::uuid END" in lg_fn
    )
    assert (
        "CASE WHEN dataset_id IS NOT NULL AND kind = 'public' "
        "THEN md5('dataset_auto/' || dataset_id::text)::uuid END" in lg_fn
    )
    settle_fn = next(s for s in up_sql if "FUNCTION settle_public_analyze()" in s)
    assert "FROM analyze_dataset_stats d" in settle_fn
    assert "FROM analyze_dataset_model_stats dm" in settle_fn
    assert "md5(" not in settle_fn
    assert settle_fn.count("'org_member:%'") == 3
    assert "'member:%'" not in settle_fn
    seed_sql = up_sql[-1]
    assert "INSERT INTO public_analyze_asks (board_id)" in seed_sql
    assert "analyze_dataset_stats" in seed_sql
    assert "analyze_dataset_model_stats" in seed_sql
    assert "ON CONFLICT DO NOTHING" in seed_sql

    down_sql: list[str] = []
    monkeypatch.setattr(op, "execute", down_sql.append)
    mod["downgrade"]()
    joined_down = "\n".join(down_sql)
    for table in (
        "analyze_dataset_stats",
        "analyze_dataset_judge_stats",
        "analyze_dataset_model_stats",
    ):
        assert f"DROP FUNCTION pa_{table}()" in joined_down
        for ev in ("insert", "delete", "update", "truncate"):
            assert f"DROP TRIGGER pa_{ev}_{table} ON {table}" in joined_down
    down_settle = next(s for s in down_sql if "FUNCTION settle_public_analyze()" in s)
    assert "FROM analyze_dataset_stats d" not in down_settle
    assert down_settle.count("'org_member:%'") == 3
    lock_idx = down_sql.index("SELECT pg_advisory_xact_lock(1034, 1)")
    del_grants_idx = down_sql.index(
        "DELETE FROM analyze_board_grants WHERE owner_kind = 'dataset'"
    )
    del_states_idx = down_sql.index(
        "DELETE FROM analyze_board_states WHERE owner_kind = 'dataset'"
    )
    del_asks_idx = next(
        i
        for i, s in enumerate(down_sql)
        if s.startswith("DELETE FROM public_analyze_asks")
    )
    del_inputs_idx = next(
        i
        for i, s in enumerate(down_sql)
        if s.startswith("DELETE FROM public_analyze_inputs")
    )
    assert lock_idx < del_grants_idx < del_states_idx < del_asks_idx < del_inputs_idx


def test_dataset_inputs_versions_and_startup_seed_cover_dataset_boards() -> None:
    """`board_inputs`, `_versions`, and `_SEED_MISSING_ASKS` all include dataset
    group, judge, and model setup tables with custom-creator and auto watches."""
    inputs_sql = " ".join(public_analyze_inputs._INPUTS.split())
    assert (
        "FROM analyze_dataset_stats d LEFT JOIN analyze_dataset_judge_stats j"
        in inputs_sql
    )
    assert (
        "FROM analyze_dataset_model_stats WHERE board_id = ANY(:boards)" in inputs_sql
    )
    assert "md5('dataset_auto/' || b.dataset_id::text)::uuid" in inputs_sql
    assert "g.kind = 'custom' AND g.created_by IS NOT NULL" in inputs_sql
    assert "s.kind = 'custom' AND s.created_by IS NOT NULL" in inputs_sql

    versions_sql = str(board_keys._versions([uuid4()]))
    assert "analyze_dataset_stats" in versions_sql
    assert "analyze_dataset_judge_stats" in versions_sql
    assert "analyze_dataset_model_stats" in versions_sql

    seed_sql = " ".join(authorized_analyze_grants._SEED_MISSING_ASKS.split())
    assert "FROM analyze_dataset_stats" in seed_sql
    assert "FROM analyze_dataset_model_stats" in seed_sql
    assert "JOIN canonical_dataset_publications dp USING (dataset_id)" in seed_sql
