"""Fast mocked unit tests for stored shared Library ranking (STA-208)."""

from __future__ import annotations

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
    TaskRunReturn,
)
from ge_api.services import dataset_reads, review, score_projection, visibility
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
    stmt = dataset_reads.publication_shared_counts_select(
        sa.literal([target_id], sa.ARRAY(sa.Uuid))
    )
    sql = _compile(stmt)

    # Scopes to target datasets and joins matched tasks directly to JobSubmission.
    assert "canonical_dataset_tasks.dataset_id = ANY" in sql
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
    """Recount resolves families + forks, locks affected rows FOR UPDATE."""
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

    updated = await dataset_reads.refresh_publication_run_counts(
        session, families=[("bench", "task-a")]
    )
    assert updated == 2

    # 1. Family lookup checks both direct members and TaskRunReturn parents.
    resolve_sql = _compile(session.scalars.await_args_list[0].args[0])
    assert CanonicalDatasetTask.__tablename__ in resolve_sql
    assert TaskRunReturn.__tablename__ in resolve_sql

    # 2. FOR UPDATE locks ONLY the affected publication rows in deterministic order.
    lock_sql = _compile(session.scalars.await_args_list[1].args[0])
    assert "FOR UPDATE" in lock_sql
    assert "ORDER BY canonical_dataset_publications.dataset_id" in lock_sql
    assert "canonical_dataset_publications.dataset_id = ANY" in lock_sql

    # 3. UPDATE guards with IS DISTINCT FROM so unchanged rows do not churn WAL.
    update_sql = _compile(session.execute.await_args_list[1].args[0])
    assert "UPDATE canonical_dataset_publications" in update_sql
    assert "IS DISTINCT FROM" in update_sql


@pytest.mark.asyncio
async def test_refresh_publication_run_counts_noops_when_no_publications_match() -> (
    None
):
    """Runs on non-benchmark tasks take zero publication locks and issue no UPDATE."""
    session = Mock()
    session.scalars = AsyncMock(return_value=_Rows([]))
    session.execute = AsyncMock()

    assert (
        await dataset_reads.refresh_publication_run_counts(
            session, families=[("private", "non-member")]
        )
        == 0
    )
    assert session.scalars.await_count == 1
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_visibility_and_review_writers_refresh_publication_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task visibility and review transitions refresh touched families' counts."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(dataset_reads, "refresh_publication_run_counts", refresh)

    # 1. visibility.set_visibility refreshes (task.org, task.name).
    task = SimpleNamespace(
        task_id=uuid4(),
        org="bench",
        name="task-a",
        contributor_id="author-1",
        visibility=TaskVisibility.LISTED,
    )
    monkeypatch.setattr(visibility, "_locked_task", AsyncMock(return_value=task))
    monkeypatch.setattr(visibility, "_require_security_approval", AsyncMock())
    vis_session = SimpleNamespace(flush=AsyncMock())
    await visibility.set_visibility(
        vis_session,  # type: ignore[arg-type]
        task,  # type: ignore[arg-type]
        Principal(user_id="author-1", role=Role.CONTRIBUTOR),
        TaskVisibility.PRIVATE,
    )
    refresh.assert_awaited_once_with(vis_session, families=[("bench", "task-a")])

    # 2. review.transition refreshes submission.task_id when moving to/from ACCEPTED.
    refresh.reset_mock()
    task_id = uuid4()
    submission = SimpleNamespace(
        submission_id=uuid4(),
        task_id=task_id,
        state=ReviewState.IN_REVIEW,
        decided_at=None,
    )
    rev_session = SimpleNamespace(execute=AsyncMock(), flush=AsyncMock())
    await review.transition(
        rev_session,  # type: ignore[arg-type]
        submission,  # type: ignore[arg-type]
        ReviewState.ACCEPTED,
    )
    refresh.assert_awaited_once_with(rev_session, task_ids=[task_id])


@pytest.mark.asyncio
async def test_score_projection_mark_skipped_refreshes_publication_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_mark_skipped refreshes stored publication counts for dequeued families."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(dataset_reads, "refresh_publication_run_counts", refresh)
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
    """_project_and_mark refreshes stored counts for projected and ended families."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(dataset_reads, "refresh_publication_run_counts", refresh)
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
    refresh.assert_awaited_once_with(
        session, families={("bench", "task-1"), ("bench", "ended-task")}
    )


def test_publication_triggers_watch_exact_required_columns_and_skip_counts() -> None:
    """Condition 4: every publication trigger watches its exact needed columns only."""
    from pathlib import Path

    from sqlalchemy.sql import visitors

    from ge_api.services import catalog_search_build

    migrations = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    shared_mig = (migrations / "20261202_shared_library_ranking.py").read_text()
    site_counts_mig = (migrations / "20261102_site_counts.py").read_text()
    run_list_mig = (migrations / "20261114_run_list_rows.py").read_text()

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

    # 3. Existing subscribers keep their watched columns untouched:
    #    - site_counts_publications: name, created_at
    #    - run_list_ask_canonical_dataset_publications: dataset_id (PK), name
    assert "UPDATE OF name, created_at" in site_counts_mig
    assert '"canonical_dataset_publications",\n        _MEMBER_RUNS' in run_list_mig
    assert '("name",)' in run_list_mig
