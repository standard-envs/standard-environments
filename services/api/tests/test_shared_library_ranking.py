"""Fast mocked unit tests for stored shared Library ranking (STA-208)."""

from __future__ import annotations

import re
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    JobSubmission,
    RunListKey,
    RunListRow,
    ScoreRefreshQueue,
    TaskRunReturn,
)
from ge_api.services import (
    canonical_task_counts,
    cli_run_import,
    dataset_reads,
    fork_run_returns,
    publication_ranking,
    review,
    score_projection,
    visibility,
)
from ge_api.services.cli_run_artifacts import DatasetRunInventory
from ge_api.services.dataset_filters import PublicationFilters
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


class _Rows:
    """Minimal SQLAlchemy result wrapper for mocked execute calls."""

    def __init__(self, rows: list[object], *, rowcount: int = 0) -> None:
        """Hold rows and rowcount for a mocked statement."""
        self._rows = rows
        self.rowcount = rowcount

    def all(self) -> list[object]:
        """Return all rows."""
        return list(self._rows)

    def first(self) -> object | None:
        """Return the first row or None."""
        return self._rows[0] if self._rows else None

    def scalars(self) -> _Rows:
        """Return self for scalar iteration."""
        return self

    def tuples(self) -> _Rows:
        """Return self for tuple iteration."""
        return self

    def __iter__(self):
        """Iterate over stored rows."""
        return iter(self._rows)


def _compile(stmt: object) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL dialect for inspection."""
    return str(
        stmt.compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def _fake_publication(
    dataset_id: UUID,
    name: str,
    *,
    signed_in_count: int,
    public_count: int,
) -> SimpleNamespace:
    """Build a minimal publication row carrying both stored count columns."""
    return SimpleNamespace(
        dataset_id=dataset_id,
        name=name,
        version="1.0.0",
        source_published_at=datetime(2026, 11, 1, tzinfo=UTC),
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        signed_in_scored_run_count=signed_in_count,
        public_scored_run_count=public_count,
    )


def _fake_dataset(dataset_id: UUID) -> SimpleNamespace:
    """Build a minimal legacy dataset row for PublicationRow."""
    return SimpleNamespace(
        dataset_id=dataset_id,
        org="bench",
        task_count=10,
        description="Benchmark description",
    )


def test_publication_model_has_both_stored_count_columns() -> None:
    """CanonicalDatasetPublication stores both signed-in and public counts."""
    columns = CanonicalDatasetPublication.__table__.c
    assert "signed_in_scored_run_count" in columns
    assert "public_scored_run_count" in columns
    assert columns["signed_in_scored_run_count"].nullable is False
    assert columns["public_scored_run_count"].nullable is False


def test_shared_recount_sql_scopes_to_targets_and_computes_both_audiences() -> None:
    """One recount statement computes signed-in and public counts without full scans."""
    target_id = uuid4()
    stmt = publication_ranking.publication_shared_counts_select(
        sa.literal([target_id], sa.ARRAY(sa.Uuid))
    )
    sql = _compile(stmt)

    # Scopes to target datasets, enforces pinned_version_of, and joins JobSubmission.
    assert "canonical_dataset_tasks.dataset_id = ANY" in sql
    assert ".org = ran.org" in sql
    assert ".name = ran.name" in sql
    assert ".version >= ran.version" in sql
    assert (
        "JOIN job_submissions ON job_submissions.task_id = ranked_target_tasks.task_id"
        in sql
    )
    # Shared signed-in rules: harbor_run, graded, not replaced, unpurged, public task.
    assert "job_submissions.kind = 'harbor_run'" in sql
    assert "job_submissions.purged_at IS NULL" in sql
    assert "superseded_agent_jobs" in sql
    assert "tasks.visibility = 'benchmark'" in sql
    assert "tasks.visibility = 'listed'" in sql
    assert "task_run_returns" in sql
    # Computes both distinct counts in one statement using FILTER for public visitors.
    assert "count(DISTINCT job_submissions.job_id) AS signed_in_count" in sql
    assert "count(DISTINCT job_submissions.job_id) FILTER (WHERE EXISTS" in sql
    assert ") AS public_count" in sql


def test_the_whole_table_count_starts_from_the_scored_jobs() -> None:
    """With no target the recount reads scored jobs once, then pinned tasks by index;
    STA-443: matching every member pair against every job ran for 18+ minutes."""
    sql = _compile(publication_ranking.publication_shared_counts_select())

    assert "scored_runs AS MATERIALIZED" in sql
    # Members join through the pinned task, so a job counts for newer pinned versions.
    assert re.search(
        r"FROM scored_runs JOIN tasks AS (\w+) ON \1\.org = scored_runs\.org"
        r" AND \1\.name = scored_runs\.name AND \1\.version >= scored_runs\.version"
        r" JOIN canonical_dataset_tasks"
        r" ON canonical_dataset_tasks\.task_id = \1\.task_id",
        sql,
    )
    assert "ranked_target_tasks" not in sql
    assert "target_members" not in sql
    # The same signed-in eligibility rules as the targeted recount.
    assert "job_submissions.kind = 'harbor_run'" in sql
    assert "job_submissions.purged_at IS NULL" in sql
    assert "superseded_agent_jobs" in sql
    assert "tasks.visibility = 'benchmark'" in sql
    assert "task_run_returns" in sql
    assert "count(DISTINCT scored_runs.job_id) AS signed_in_count" in sql
    assert (
        "count(DISTINCT scored_runs.job_id) FILTER (WHERE scored_runs.public)"
        " AS public_count"
    ) in sql


@pytest.mark.asyncio
async def test_the_startup_drift_scan_never_builds_member_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup scan's statement recounts from the scored jobs, not member pairs."""
    passed: dict[str, object] = {}

    async def fake_pass(_sessions, **kwargs):
        """Keep the drift statement the startup pass would run."""
        passed.update(kwargs)
        return 0

    monkeypatch.setattr(publication_ranking, "run_startup_reconcile_pass", fake_pass)

    await publication_ranking.refresh_all_publication_run_counts(Mock())

    sql = _compile(passed["drift_stmt"])
    assert passed["lock_name"] == "ge.publication_ranking.startup"
    assert "scored_runs AS MATERIALIZED" in sql
    assert "ranked_target_tasks" not in sql


@pytest.mark.asyncio
async def test_list_publications_reads_stored_columns_with_no_job_joins() -> None:
    """Signed-in viewers share signed_in_scored_run_count; anonymous uses public."""
    d_a, d_b = uuid4(), uuid4()
    pub_a = _fake_publication(d_a, "alpha", signed_in_count=7, public_count=2)
    pub_b = _fake_publication(d_b, "beta", signed_in_count=3, public_count=5)
    contributor = Principal(user_id="member-1", role=Role.CONTRIBUTOR)
    other = Principal(user_id="member-2", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="admin-1", role=Role.ADMIN)

    statements_by_viewer: dict[str, str] = {}
    listings_by_viewer: dict[str, dataset_reads.PublicationListing] = {}
    for label, principal, rank_rows in (
        ("anonymous", None, [(d_b, 5), (d_a, 2)]),
        ("contributor", contributor, [(d_a, 7), (d_b, 3)]),
        ("other", other, [(d_a, 7), (d_b, 3)]),
        ("admin", admin, [(d_a, 7), (d_b, 3)]),
    ):
        session = Mock()
        session.execute = AsyncMock(
            side_effect=[
                _Rows(rank_rows),
                _Rows([(pub_a, _fake_dataset(d_a)), (pub_b, _fake_dataset(d_b))]),
            ]
        )
        listings_by_viewer[label] = await dataset_reads.list_publications(
            session, principal, limit=10, offset=0
        )
        rank_sql = _compile(session.execute.await_args_list[0].args[0])
        statements_by_viewer[label] = rank_sql
        # Zero live job or run_list_rows scans on GET /datasets.
        assert JobSubmission.__tablename__ not in rank_sql
        assert RunListRow.__tablename__ not in rank_sql
        assert RunListKey.__tablename__ not in rank_sql

    # Anonymous orders by public_scored_run_count; signed-in viewers use signed_in.
    assert "public_scored_run_count DESC" in statements_by_viewer["anonymous"]
    assert "signed_in_scored_run_count" not in statements_by_viewer["anonymous"]
    for label in ("contributor", "other", "admin"):
        assert "signed_in_scored_run_count DESC" in statements_by_viewer[label]
        assert "public_scored_run_count" not in statements_by_viewer[label]

    # Two eligible signed-in viewers and admin see identical counts and order.
    expected_signed_in = [(d_a, 7), (d_b, 3)]
    for label in ("contributor", "other", "admin"):
        assert [
            (row.publication.dataset_id, row.scored_run_count)
            for row in listings_by_viewer[label].rows
        ] == expected_signed_in
    assert (
        listings_by_viewer["contributor"].order_digest
        == listings_by_viewer["other"].order_digest
        == listings_by_viewer["admin"].order_digest
    )
    # Anonymous order reflects public_scored_run_count (Condition 2).
    assert [
        (row.publication.dataset_id, row.scored_run_count)
        for row in listings_by_viewer["anonymous"].rows
    ] == [(d_b, 5), (d_a, 2)]


@pytest.mark.asyncio
async def test_list_publications_preserves_viewer_filtered_publication_visibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Condition 1: publication filtering still passes principal through untouched."""
    viewer = Principal(user_id="member-1", role=Role.CONTRIBUTOR)
    filters = PublicationFilters(domains=("finance_accounting",))
    seen: list[tuple[Principal | None, PublicationFilters]] = []

    real_conditions = dataset_reads.publication_conditions

    def spy_conditions(principal, active_filters, **kwargs):
        """Record principal and filters before delegating to real conditions."""
        seen.append((principal, active_filters))
        return real_conditions(principal, active_filters, **kwargs)

    monkeypatch.setattr(dataset_reads, "publication_conditions", spy_conditions)
    session = Mock()
    session.execute = AsyncMock(return_value=_Rows([]))

    await dataset_reads.list_publications(
        session, viewer, limit=10, offset=0, filters=filters
    )
    assert seen == [(viewer, filters)]


@pytest.mark.asyncio
async def test_get_publication_reads_stored_column_per_audience() -> None:
    """get_publication reads stored count directly without a JobSubmission subquery."""
    dataset_id = uuid4()
    pub = _fake_publication(dataset_id, "alpha", signed_in_count=9, public_count=4)
    dataset = _fake_dataset(dataset_id)

    for principal, expected in (
        (None, 4),
        (Principal(user_id="member-1", role=Role.CONTRIBUTOR), 9),
        (Principal(user_id="admin-1", role=Role.ADMIN), 9),
    ):
        session = Mock()
        session.execute = AsyncMock(return_value=_Rows([(pub, dataset)]))
        session.scalars = AsyncMock(return_value=_Rows([]))
        detail = await dataset_reads.get_publication(session, principal, dataset_id)
        assert detail is not None
        assert detail.scored_run_count == expected
        sql = _compile(session.execute.await_args.args[0])
        assert JobSubmission.__tablename__ not in sql


@pytest.mark.asyncio
async def test_refresh_publication_run_counts_locks_only_affected_rows_in_order() -> (
    None
):
    """Recount resolves families + forks, locks affected rows FOR NO KEY UPDATE."""
    d1, d2 = sorted((uuid4(), uuid4()))
    session = Mock()
    session.scalars = AsyncMock(
        side_effect=[
            _Rows([d2, d1]),  # affected dataset_ids resolved from families
            _Rows([d1, d2]),  # locked dataset_ids returned in ORDER BY order
        ]
    )
    session.execute = AsyncMock(
        side_effect=[
            _Rows([(d1, 5, 3)]),  # d2 has 0 eligible runs -> must reset to (0, 0)
            _Rows([], rowcount=2),  # UPDATE changed rows
        ]
    )

    updated = await publication_ranking.refresh_publication_run_counts(
        session, families=[("bench", "task-a"), ("bench", "task-b")]
    )
    assert updated == 2

    # 1. Family lookup binds arrays across direct, fork-parent, and pinned-fork arms.
    resolve_sql = _compile(session.scalars.await_args_list[0].args[0])
    assert CanonicalDatasetTask.__tablename__ in resolve_sql
    assert TaskRunReturn.__tablename__ in resolve_sql
    assert "task_run_returns.parent_org" in resolve_sql
    assert "task_run_returns.parent_name" in resolve_sql
    assert "unnest(" in resolve_sql

    # 2. Locks ONLY the affected publication rows in deterministic order, in a mode a
    # rebuild's foreign-key check passes (STA-1287).
    lock_sql = _compile(session.scalars.await_args_list[1].args[0])
    assert "FOR NO KEY UPDATE" in lock_sql
    assert "ORDER BY canonical_dataset_publications.dataset_id" in lock_sql
    assert "canonical_dataset_publications.dataset_id = ANY" in lock_sql

    # 3. UPDATE binds exact counts for both rows (d2 resets to 0, 0) with IS DISTINCT.
    update_stmt = session.execute.await_args_list[1].args[0]
    compiled_update = update_stmt.compile(dialect=postgresql.dialect())
    update_sql = str(compiled_update)
    assert "UPDATE canonical_dataset_publications" in update_sql
    assert "IS DISTINCT FROM" in update_sql
    assert list(compiled_update.params.values()) == [d1, 5, 3, d2, 0, 0]


@pytest.mark.asyncio
async def test_refresh_publication_run_counts_noops_when_no_publications_match() -> (
    None
):
    """Runs on non-benchmark tasks take zero publication locks and issue no UPDATE."""
    session = Mock()
    session.scalars = AsyncMock(return_value=_Rows([]))
    session.execute = AsyncMock()

    assert (
        await publication_ranking.refresh_publication_run_counts(
            session, families=[("private", "non-member")]
        )
        == 0
    )
    assert session.scalars.await_count == 1
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_lock_publications_takes_all_families_rows_in_one_sorted_statement() -> (
    None
):
    """The rows of every named family lock in one id-ordered statement, in the recount's
    mode, and nothing is counted or written."""
    d1, d2 = sorted((uuid4(), uuid4()))
    session = Mock()
    session.scalars = AsyncMock(side_effect=[_Rows([d2, d1]), _Rows([d1, d2])])
    session.execute = AsyncMock()

    await publication_ranking.lock_publications(
        session, {("bench", "task-b"), ("bench", "task-a")}
    )

    resolve, lock = (call.args[0] for call in session.scalars.await_args_list)
    bound = resolve.compile(dialect=postgresql.dialect()).params.values()
    assert ["task-a", "task-b"] in [list(v) for v in bound if not isinstance(v, str)]
    lock_sql = _compile(lock)
    assert "FOR NO KEY UPDATE" in lock_sql
    assert "ORDER BY canonical_dataset_publications.dataset_id" in lock_sql
    assert [d1, d2] in lock.compile(dialect=postgresql.dialect()).params.values()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_all_publication_run_counts_reconciles_drifted_per_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup pass coalesces with advisory lock, scans lock-free, fixes one per tx."""
    from contextlib import asynccontextmanager

    d1, d2 = sorted((uuid4(), uuid4()))
    lock_conn = Mock()
    lock_conn.scalar = AsyncMock(return_value=True)
    lock_conn.scalars = AsyncMock(return_value=_Rows([d1, d2]))
    lock_conn.execute = AsyncMock()
    lock_conn.rollback = AsyncMock()
    lock_conn.commit = AsyncMock()

    tx_sessions: list[Mock] = []
    bound_conns: list[object] = []
    calls: list[list[UUID]] = []

    async def fake_refresh(_session, *, dataset_ids=()):
        """Record per-publication refresh calls in separate transactions."""
        calls.append(list(dataset_ids))
        return 1

    monkeypatch.setattr(
        publication_ranking, "refresh_publication_run_counts", fake_refresh
    )

    @asynccontextmanager
    async def connect():
        """Yield the pinned lock connection for lock, scan, and unlock."""
        yield lock_conn

    class _SessionMaker:
        """Minimal bound sessionmaker yielding fresh per-publication write sessions."""

        kw = {"bind": SimpleNamespace(connect=connect)}

        @asynccontextmanager
        async def __call__(self, *, bind=None):
            """Yield a fresh write session bound to the pinned connection."""
            bound_conns.append(bind)
            s = Mock()
            s.commit = AsyncMock()
            tx_sessions.append(s)
            yield s

    updated = await publication_ranking.refresh_all_publication_run_counts(
        _SessionMaker()  # type: ignore[arg-type]
    )
    assert updated == 2
    assert calls == [[d1], [d2]]
    assert bound_conns == [lock_conn, lock_conn]
    assert len(tx_sessions) == 2
    assert all(s.commit.await_count == 1 for s in tx_sessions)
    advisory_sql = _compile(lock_conn.scalar.await_args.args[0])
    assert "pg_try_advisory_lock" in advisory_sql
    unlock_sql = _compile(lock_conn.execute.await_args.args[0])
    assert "pg_advisory_unlock" in unlock_sql
    assert lock_conn.rollback.await_count == 2
    assert lock_conn.commit.await_count == 1
    drift_sql = _compile(lock_conn.scalars.await_args.args[0])
    assert "FOR UPDATE" not in drift_sql
    assert "IS DISTINCT FROM" in drift_sql

    # returned_fork_families binds parent families as arrays on task_run_returns.
    fork_session = Mock()
    fork_session.execute = AsyncMock(return_value=_Rows([("u-org", "fork-a")]))
    assert await publication_ranking.returned_fork_families(
        fork_session, [("bench", "task-a")]
    ) == {("u-org", "fork-a")}
    fork_sql = _compile(fork_session.execute.await_args.args[0])
    assert "task_run_returns.parent_org" in fork_sql
    assert "unnest(" in fork_sql

    # When another worker already holds the startup advisory lock, skip immediately.
    busy_conn = Mock()
    busy_conn.scalar = AsyncMock(return_value=False)
    busy_conn.scalars = AsyncMock()
    busy_conn.rollback = AsyncMock()

    @asynccontextmanager
    async def busy_connect():
        """Yield a connection that fails to acquire the non-blocking advisory lock."""
        yield busy_conn

    class _BusySessionMaker:
        """Bound sessionmaker whose advisory lock acquisition returns False."""

        kw = {"bind": SimpleNamespace(connect=busy_connect)}

    assert (
        await publication_ranking.refresh_all_publication_run_counts(
            _BusySessionMaker()  # type: ignore[arg-type]
        )
        == 0
    )
    busy_conn.scalars.assert_not_awaited()
    assert busy_conn.rollback.await_count == 1


@pytest.mark.asyncio
async def test_visibility_and_review_writers_queue_score_refresh_for_lock_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Visibility and review writers lock the task's member rows, then enqueue
    ScoreRefreshQueue for lock order."""
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_writes)
    # 1. visibility.set_visibility queues (task.org, task.name) cleanly.
    task = SimpleNamespace(
        task_id=uuid4(),
        org="bench",
        name="task-a",
        contributor_id="author-1",
        visibility=TaskVisibility.LISTED,
    )
    monkeypatch.setattr(visibility, "_locked_task", AsyncMock(return_value=task))
    monkeypatch.setattr(visibility, "_require_security_approval", AsyncMock())
    monkeypatch.setattr(
        canonical_task_counts, "lock_canonical_members", AsyncMock(return_value=[])
    )
    added: list[object] = []
    vis_session = SimpleNamespace(add=added.append, flush=AsyncMock())
    await visibility.set_visibility(
        vis_session,  # type: ignore[arg-type]
        task,  # type: ignore[arg-type]
        Principal(user_id="author-1", role=Role.CONTRIBUTOR),
        TaskVisibility.PRIVATE,
    )
    assert len(added) == 1
    queued = added[0]
    assert isinstance(queued, ScoreRefreshQueue)
    assert (queued.task_org, queued.task_name) == ("bench", "task-a")
    lock_writes.assert_awaited_once_with(vis_session, tasks=[task.task_id])

    # No-op visibility patch enqueues and locks nothing.
    added.clear()
    await visibility.set_visibility(
        vis_session,  # type: ignore[arg-type]
        task,  # type: ignore[arg-type]
        Principal(user_id="author-1", role=Role.CONTRIBUTOR),
        TaskVisibility.PRIVATE,
    )
    assert added == []
    lock_writes.assert_awaited_once()

    # 2. review.transition queues submission.task_id when moving to/from ACCEPTED.
    task_id = uuid4()
    submission = SimpleNamespace(
        submission_id=uuid4(),
        task_id=task_id,
        state=ReviewState.IN_REVIEW,
        decided_at=None,
    )
    rev_session = SimpleNamespace(execute=AsyncMock(), flush=AsyncMock())
    monkeypatch.setattr(
        canonical_task_counts,
        "refresh_canonical_member_readiness",
        AsyncMock(return_value=0),
    )
    await review.transition(
        rev_session,  # type: ignore[arg-type]
        submission,  # type: ignore[arg-type]
        ReviewState.ACCEPTED,
    )
    lock_writes.assert_awaited_with(rev_session, tasks=[task_id])
    assert rev_session.execute.await_count == 3
    lock_sql = _compile(rev_session.execute.await_args_list[0].args[0])
    assert "FROM tasks" in lock_sql and "FOR UPDATE" in lock_sql
    queue_sql = _compile(rev_session.execute.await_args_list[2].args[0])
    assert "INSERT INTO score_refresh_queue (task_org, task_name)" in queue_sql
    assert str(task_id) in queue_sql


@pytest.mark.asyncio
async def test_cli_run_import_refreshes_publication_counts_on_replay_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay repairs refresh publication counts through project_then_mark."""
    from contextlib import asynccontextmanager
    from pathlib import Path

    pub_id = uuid4()
    item = SimpleNamespace(
        run_exists=True,
        analysis_exists=True,
        run_job_id=uuid4(),
        analysis_job_id=uuid4(),
        target=SimpleNamespace(task=SimpleNamespace(org="bench", name="task-1")),
        artifact=SimpleNamespace(
            source_trial_id=uuid4(),
            trial_name="t-1",
            source_job_dir="/tmp/job",
            source_trial_dir="/tmp/trial",
            trial_digest="sha256:" + "a" * 64,
            job_digest="sha256:" + "b" * 64,
            analysis=SimpleNamespace(
                source_analysis_trial_id=uuid4(),
                source_job_dir="/tmp/ajob",
                source_trial_dir="/tmp/atrial",
                trial_digest="sha256:" + "c" * 64,
                job_digest="sha256:" + "d" * 64,
                report={},
                source_report_path="/tmp/report",
                report_digest="sha256:" + "e" * 64,
            ),
        ),
    )
    monkeypatch.setattr(
        cli_run_import, "_resolve_evidence_policy", lambda inv, pol: pol
    )
    monkeypatch.setattr(
        cli_run_import, "_plan", AsyncMock(return_value=([item], 1, pub_id, ()))
    )
    monkeypatch.setattr(cli_run_import, "prelock_trial_identities", AsyncMock())
    monkeypatch.setattr(cli_run_import, "_ingest_run", AsyncMock())
    monkeypatch.setattr(cli_run_import, "_ingest_analysis", AsyncMock())
    monkeypatch.setattr(cli_run_import, "_recorded_snapshots", AsyncMock())
    monkeypatch.setattr(
        cli_run_import,
        "_store_planned_evidence",
        AsyncMock(return_value={item.run_job_id: None, item.analysis_job_id: None}),
    )
    monkeypatch.setattr(
        cli_run_import, "_attach_artifacts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(cli_run_import, "_candidate_payload", lambda _: {})
    monkeypatch.setattr(
        cli_run_import, "_safe_job_config", lambda _: {"agents": [{"name": "a"}]}
    )
    monkeypatch.setattr(
        cli_run_import, "_validate_typed_call_source", lambda *a, **k: None
    )
    monkeypatch.setattr(cli_run_import, "_batch_pre_upload_validation", lambda _: None)
    monkeypatch.setattr(cli_run_import, "_observed_count", AsyncMock(return_value=3))
    monkeypatch.setattr(
        cli_run_import, "_report", lambda *a, **k: SimpleNamespace(ok=True)
    )

    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(publication_ranking, "refresh_publication_run_counts", refresh)
    monkeypatch.setattr(
        canonical_task_counts, "lock_canonical_members", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "refresh_canonical_task_counts",
        AsyncMock(return_value=0),
    )

    async def fake_project_then_mark(_session, mark):
        """Run the mark callback inline without touching Postgres."""
        await mark()

    monkeypatch.setattr(score_projection, "project_then_mark", fake_project_then_mark)

    @asynccontextmanager
    async def nested():
        """No-op savepoint context manager for unit testing."""
        yield

    session = SimpleNamespace(begin_nested=nested)
    await cli_run_import.apply_cli_run_import(
        lambda: nullcontext(session),  # type: ignore[arg-type]
        DatasetRunInventory("example/benchmark", "accepted-run", ()),
        Principal(user_id="u1", role=Role.ADMIN),
        storage=Mock(),
        private_storage=Mock(),
        snapshot_root=Path("/tmp"),
    )
    refresh.assert_awaited_once_with(
        session, families=[("bench", "task-1")], dataset_ids=[pub_id]
    )


@pytest.mark.asyncio
async def test_score_projection_mark_skipped_refreshes_publication_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_mark_skipped refreshes stored publication counts for dequeued families."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(publication_ranking, "refresh_publication_run_counts", refresh)
    monkeypatch.setattr(
        canonical_task_counts, "lock_canonical_members", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "refresh_canonical_task_counts",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.mark_round_registry", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_family_boards", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.store_task_totals", AsyncMock()
    )

    async def run_inline(_session, work):
        """Run isolated projection work inline for unit testing."""
        await work()
        return None

    monkeypatch.setattr(score_projection, "_isolated", run_inline)
    session = Mock()

    failed = await score_projection._mark_skipped(session, {("bench", "task-1"): [101]})
    assert failed == 0
    refresh.assert_awaited_once_with(session, families={("bench", "task-1")})


@pytest.mark.asyncio
async def test_score_projection_project_and_mark_refreshes_publication_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_project_and_mark refreshes the projected family's stored counts alone: a run's
    end changes no count of its other tasks."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(publication_ranking, "refresh_publication_run_counts", refresh)
    monkeypatch.setattr(
        canonical_task_counts, "lock_canonical_members", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "refresh_canonical_task_counts",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(score_projection, "project_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "_note_projection", Mock())
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.mark_round_registry", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_family_boards", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.store_task_totals", AsyncMock()
    )
    monkeypatch.setattr("ge_api.services.analyze_rebuild.request_rebuilds", Mock())

    plan = SimpleNamespace(
        rows=[SimpleNamespace(queue_id=1, job_id=uuid4())],
        jobs=set(),
        ended={("bench", "ended-task")},
        finished=set(),
        marks={("bench", "task-1"), ("bench", "ended-task")},
        holds=False,
        going=False,
        closed=set(),
        marks_family=False,
        removes=False,
    )
    tally = SimpleNamespace(laps={}, line=SimpleNamespace())
    session = SimpleNamespace(sync_session=SimpleNamespace())

    await score_projection._project_and_mark(
        session,  # type: ignore[arg-type]
        "bench",
        "task-1",
        plan,  # type: ignore[arg-type]
        tally,  # type: ignore[arg-type]
    )
    refresh.assert_awaited_once_with(session, families={("bench", "task-1")})


def test_publication_triggers_and_backfill_sql_match_contract() -> None:
    """Condition 4 + backfill parity: triggers watch needed columns and backfill."""
    from pathlib import Path

    from sqlalchemy.sql import visitors

    from ge_api.services import catalog_search_build, harbor_dataset_publish

    migrations = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    shared_mig = (migrations / "20261202_shared_library_ranking.py").read_text()
    site_counts_mig = (migrations / "20261102_site_counts.py").read_text()
    run_list_mig = (migrations / "20261114_run_list_rows.py").read_text()
    publish_src = Path(harbor_dataset_publish.__file__).read_text()

    # 1. Membership constraint trigger: needs INSERT + UPDATE of dataset_id only.
    assert "AFTER INSERT ON canonical_dataset_publications" in shared_mig
    assert "WHEN (OLD.dataset_id IS DISTINCT FROM NEW.dataset_id)" in shared_mig

    # 2. Catalog search trigger: prove by AST walk which publication columns the
    #    index builder reads, and verify the narrowed trigger watches all of them.
    pub_table = CanonicalDatasetPublication.__table__
    search_pub_cols = {
        element.name
        for stmt in (
            catalog_search_build.current_publications(),
            catalog_search_build.task_rows(),
        )
        for element in visitors.iterate(stmt)
        if isinstance(element, sa.Column) and element.table is pub_table
    }
    assert search_pub_cols == {"dataset_id", "name", "created_at"}
    assert (
        "AFTER INSERT OR DELETE OR UPDATE OF dataset_id, name, created_at OR TRUNCATE"
        in shared_mig
    )
    assert "signed_in_scored_run_count" not in search_pub_cols
    assert "public_scored_run_count" not in search_pub_cols

    # 3. Existing subscribers keep their watched columns (`name`, `created_at`, PK).
    assert "UPDATE OF name, created_at" in site_counts_mig
    assert '"canonical_dataset_publications",\n        _MEMBER_RUNS' in run_list_mig
    assert '("name",)' in run_list_mig

    # 4. Backfill SQL covers both audiences, forks, zero-reset, and publisher wiring.
    assert "count(DISTINCT job_id)::bigint AS signed_in_count" in shared_mig
    assert "FILTER (WHERE is_public)::bigint AS public_count" in shared_mig
    assert "coalesce(c.signed_in_count, 0)" in shared_mig
    assert "coalesce(c.public_count, 0)" in shared_mig
    assert "await lock_families(" in publish_src
    assert (
        "refresh_publication_run_counts(session, dataset_ids=[dataset.dataset_id])"
        in publish_src
    )


@pytest.mark.asyncio
async def test_fork_return_removal_queues_both_parent_and_fork_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """undo_return and revalidate_returns queue both parent and removed fork family,
    and revalidation locks the member rows its delete rewrites first."""
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_writes)
    fork_id = uuid4()
    found = SimpleNamespace(parent_org="bench", parent_name="parent-task")
    fork_task = SimpleNamespace(org="user-org", name="fork-task")

    undo_added: list[object] = []
    undo_session = SimpleNamespace(
        get=AsyncMock(side_effect=[found, fork_task]),
        delete=AsyncMock(),
        add=undo_added.append,
    )
    await fork_run_returns.undo_return(
        undo_session,  # type: ignore[arg-type]
        fork_id,
    )
    assert [
        (r.task_org, r.task_name)
        for r in undo_added
        if isinstance(r, ScoreRefreshQueue)
    ] == [("bench", "parent-task"), ("user-org", "fork-task")]
    lock_writes.assert_awaited_once_with(
        undo_session,
        keys=[fork_id],
        families=[("bench", "parent-task")],
        task_ids=[fork_id],
    )
    lock_writes.reset_mock()

    reval_added: list[object] = []
    deleted_row = SimpleNamespace(
        fork_task_id=fork_id, parent_org="bench", parent_name="parent-task"
    )
    reval_session = SimpleNamespace(
        scalars=AsyncMock(return_value=[fork_id]),
        execute=AsyncMock(
            side_effect=[_Rows([deleted_row]), _Rows([("user-org", "fork-task")])]
        ),
        add=reval_added.append,
    )
    removed = await fork_run_returns.revalidate_returns(
        reval_session,  # type: ignore[arg-type]
        [fork_id],
    )
    assert removed == {fork_id}
    lock_writes.assert_awaited_once_with(
        reval_session, keys=[fork_id], task_ids=[fork_id]
    )
    assert [
        (r.task_org, r.task_name)
        for r in reval_added
        if isinstance(r, ScoreRefreshQueue)
    ] == [("bench", "parent-task"), ("user-org", "fork-task")]


@pytest.mark.asyncio
async def test_revalidation_locks_the_keys_of_the_forks_it_may_remove(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revalidating a parent locks the keys of the forks returned to it, which its
    delete's trigger rewrites, and deletes among those returns only."""
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_writes)
    parent_id, fork_id = uuid4(), uuid4()
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[fork_id]),
        execute=AsyncMock(return_value=_Rows([])),
        add=Mock(),
    )
    removed = await fork_run_returns.revalidate_returns(
        session,
        [parent_id],
    )
    assert removed == set()
    lock_writes.assert_awaited_once_with(session, keys=[fork_id], task_ids=[parent_id])
    (delete,) = session.execute.await_args.args
    compiled = delete.compile(dialect=postgresql.dialect())
    assert "task_run_returns.parent_task_id = ANY" not in str(compiled)
    assert [fork_id] in compiled.params.values()


@pytest.mark.asyncio
async def test_revalidation_with_no_return_named_locks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An image repair naming no returned fork locks no member rows and deletes none."""
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_writes)
    session = SimpleNamespace(scalars=AsyncMock(return_value=[]), execute=AsyncMock())
    removed = await fork_run_returns.revalidate_returns(
        session,
        [uuid4(), uuid4()],
    )
    assert removed == set()
    lock_writes.assert_not_awaited()
    session.execute.assert_not_awaited()
