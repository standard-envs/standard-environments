"""Mock-read regression tests for stored home-ranking eligibility."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CTE, Lateral, Subquery

from ge_api.db.tables import (
    CanonicalDatasetTask,
    JobSubmission,
    RunListAsk,
    RunListKey,
    RunListRow,
    RunListState,
    User,
)
from ge_api.services import dataset_reads, run_visibility
from ge_api.services.run_list_rows import SHAPE
from ge_api.services.task_access import QueryViewer
from ge_core.ports.identity import Principal, Role


@dataclass(frozen=True, slots=True)
class _Job:
    """One run and its stored and live eligibility facts."""

    job_id: UUID
    task_id: UUID
    row_job_id: UUID | None
    shape: str | None
    stored_graded: bool
    stored_visible: bool
    live_graded: bool
    live_visible: bool
    shared_visible: bool = False
    purged: bool = False


@dataclass(frozen=True, slots=True)
class _Publication:
    """Small publication row returned by the fake page read."""

    dataset_id: UUID
    name: str
    source_published_at: None = None


@dataclass(frozen=True, slots=True)
class _Dataset:
    """Small legacy dataset row paired with a publication."""

    description: str = ""


class _Rows:
    """Result object for the fake async session."""

    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        """Store rows for SQLAlchemy result methods used by the service."""
        self._rows = rows

    def all(self) -> list[tuple[object, ...]]:
        """Return the supplied result rows."""
        return self._rows

    def tuples(self) -> _Rows:
        """Support the tuple-result view used by the taxonomy count read."""
        return self


def _walk(statement: object):
    """Walk a SQLAlchemy tree, expanding named query nodes."""
    pending = [statement]
    visited: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        yield node
        if isinstance(node, (CTE, Lateral, Subquery)):
            pending.append(node.element)
        get_children = getattr(node, "get_children", None)
        if get_children is not None:
            pending.extend(get_children())


def _named(statement: object, node_type: type, name: str) -> object:
    """Find a named query node or fail with a focused message."""
    for node in _walk(statement):
        if isinstance(node, node_type) and getattr(node, "name", None) == name:
            return node
    raise AssertionError(f"missing production query node {name}")


def _contains(statement: object, expression: object) -> bool:
    """Check whether a production guard appears in a named query arm."""
    return any(
        getattr(node, "compare", lambda other: False)(expression)
        for node in _walk(statement)
    )


def _viewer_rank_key_array() -> ColumnElement[list[str]]:
    """Build the expected stored-preference lookup with its typed fallback."""
    viewer_id = sa.bindparam(
        "catalog_rank_viewer_id", type_=User.user_id.type, required=True
    )
    fallback = sa.bindparam(
        "catalog_rank_fallback_keys", type_=sa.ARRAY(sa.Text), required=True
    )
    stored = (
        sa.select(User.permissions).where(User.user_id == viewer_id).scalar_subquery()
    )
    return sa.func.coalesce(stored, fallback)


class _Session:
    """Mock the ranking read using the production CTE's named arms and guards."""

    def __init__(
        self,
        jobs: tuple[_Job, ...],
        asked_ids: set[UUID],
        publications: dict[UUID, _Publication],
        datasets: dict[UUID, _Dataset],
        publication_by_task: dict[UUID, UUID],
        live_guards: tuple[ColumnElement[bool], ...],
        viewer_keys: ColumnElement[list[str]],
        principal: Principal | None,
        build_shape: str | None,
        shared_guard: ColumnElement[bool],
        evidence_guard: ColumnElement[bool],
    ) -> None:
        """Store fixture rows and expected guard expressions."""
        self.jobs = jobs
        self.asked_ids = asked_ids
        self.publications = publications
        self.datasets = datasets
        self.publication_by_task = publication_by_task
        self.live_guards = live_guards
        self.viewer_keys = viewer_keys
        self.principal = principal
        self.build_shape = build_shape
        self.shared_guard = shared_guard
        self.evidence_guard = evidence_guard
        self.ranked_job_ids: set[UUID] = set()
        self.statements: list[sa.Executable] = []
        self._ordered_ids: list[UUID] = []

    def _eligible_jobs(self, statement: sa.Executable) -> list[_Job]:
        """Guard the real arm wiring, then apply it to fake run rows."""
        ranked = next(
            (
                node
                for node in _walk(statement)
                if isinstance(node, CTE) and node.name == "catalog_ranked_jobs"
            ),
            None,
        )
        if ranked is None:
            live = _named(statement, CTE, "catalog_live_graded_jobs")
            assert all(
                _contains(live.element.whereclause, guard) for guard in self.live_guards
            )
            eligible = [
                job
                for job in self.jobs
                if job.live_graded and job.live_visible and not job.purged
            ]
            self.ranked_job_ids = {job.job_id for job in eligible}
            return eligible

        ranked = _named(statement, CTE, "catalog_ranked_jobs")
        fresh = ranked.element.selects[0]
        pending = _named(ranked, CTE, "catalog_pending_jobs")
        live = _named(ranked, Lateral, "catalog_pending_eligible")
        live_select = live.element
        if isinstance(live_select, Subquery):
            live_select = live_select.element
        fallback = _named(statement, CTE, "catalog_live_graded_jobs")

        built = (sa.select(RunListState.shape).scalar_subquery() == SHAPE).is_(True)
        fallback_enabled = built.is_not(True)
        assert _contains(fresh.whereclause, built)
        assert _contains(pending.element.whereclause, built)
        assert _contains(fallback.element.whereclause, fallback_enabled)

        current = sa.and_(
            RunListRow.job_id.is_not(None),
            RunListRow.shape == SHAPE,
            JobSubmission.job_id.not_in(sa.select(RunListAsk.job_id)),
        )
        purged_guard = JobSubmission.purged_at.is_(None)
        kind_guard = JobSubmission.kind == run_visibility.HARBOR_RUN_KIND
        assert _contains(fresh.whereclause, current)
        assert _contains(pending.element.whereclause, current.is_not(True))
        for arm in (fresh, pending.element, fallback.element):
            assert any(
                predicate.compare(purged_guard) for predicate in arm._where_criteria
            ), "ranking arm must independently exclude purged jobs"
        assert _contains(fresh.whereclause, kind_guard)
        assert _contains(pending.element.whereclause, kind_guard)
        assert _contains(fallback.element.whereclause, kind_guard)
        assert _contains(fresh.whereclause, RunListRow.graded.is_(True))
        assert _contains(fresh.whereclause, self.evidence_guard)
        stored_key_guard = sa.exists().where(
            RunListKey.job_id == RunListRow.job_id,
            RunListKey.key == sa.any_(self.viewer_keys),
        )
        key_readable = _contains(
            fresh.whereclause, RunListKey.key == sa.any_(self.viewer_keys)
        )
        if self.principal is not None and self.principal.is_admin:
            evidence_count = sum(
                clause.compare(self.evidence_guard) for clause in fresh._where_criteria
            )
            assert evidence_count == 1
            assert not key_readable
            assert not _contains(fresh.whereclause, self.shared_guard)
        else:
            assert _contains(fresh.whereclause, RunListKey.job_id == RunListRow.job_id)
            assert key_readable
            if self.principal is not None:
                assert _contains(
                    fresh.whereclause,
                    sa.or_(stored_key_guard, self.shared_guard),
                )
        assert all(
            _contains(live_select.whereclause, guard) for guard in self.live_guards
        )

        eligible = []
        for job in self.jobs:
            live_ok = job.live_graded and job.live_visible and not job.purged
            if self.build_shape != SHAPE:
                if live_ok:
                    eligible.append(job)
                continue
            current_row = (
                job.row_job_id is not None
                and job.shape == SHAPE
                and job.job_id not in self.asked_ids
            )
            shared_ok = self.principal is not None and job.shared_visible
            readable = (
                (self.principal is not None and self.principal.is_admin)
                or job.stored_visible
                or shared_ok
            )
            stored_ok = not job.purged and job.stored_graded and readable
            if (current_row and stored_ok) or (not current_row and live_ok):
                eligible.append(job)
        self.ranked_job_ids = {job.job_id for job in eligible}
        return eligible

    async def execute(
        self, statement: sa.Executable, params: dict[str, object] | None = None
    ) -> _Rows:
        """Return counts and page rows from fake reads."""
        self.statements.append(statement)
        if len(self.statements) == 1:
            counts: Counter[UUID] = Counter()
            for job in self._eligible_jobs(statement):
                counts[self.publication_by_task[job.task_id]] += 1
            self._ordered_ids = sorted(
                self.publications,
                key=lambda dataset_id: (
                    -counts[dataset_id],
                    self.publications[dataset_id].name,
                ),
            )
            return _Rows(
                [(dataset_id, counts[dataset_id]) for dataset_id in self._ordered_ids]
            )
        if len(self.statements) == 2:
            return _Rows(
                [
                    (self.publications[dataset_id], self.datasets[dataset_id])
                    for dataset_id in self._ordered_ids
                ]
            )
        return _Rows([])


@dataclass(frozen=True, slots=True)
class _RankingCase:
    """A mock listing and the rows that drive its ranking assertions."""

    session: _Session
    listing: dataset_reads.PublicationListing
    publications: tuple[UUID, UUID, UUID]
    jobs: dict[str, _Job]


@pytest.mark.parametrize("build_shape", [SHAPE, None], ids=["built", "no-state"])
@pytest.mark.parametrize("principal_kind", ["anonymous", "reader", "admin"])
@pytest.mark.asyncio
async def test_home_ranking_uses_stored_current_rows_and_live_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
    build_shape: str | None,
    principal_kind: str,
) -> None:
    """Build state and viewer visibility select the corresponding ranking arms."""
    case = await _run_home_ranking_case(monkeypatch, build_shape, principal_kind)
    assert len(case.session.statements) == 2
    current_publication, next_publication, empty_publication = case.publications
    jobs = case.jobs
    expected_job_ids = (
        (
            {
                jobs["current_stored"].job_id,
                jobs["asked_live"].job_id,
                jobs["missing_live"].job_id,
                jobs["stale_live"].job_id,
            }
            | (
                {jobs["current_shared"].job_id}
                if principal_kind in {"reader", "admin"}
                else set()
            )
            | (
                {jobs["current_admin_only"].job_id}
                if principal_kind == "admin"
                else set()
            )
        )
        if build_shape == SHAPE
        else {
            jobs["current_ungraded"].job_id,
            jobs["current_shared"].job_id,
            jobs["stale_live"].job_id,
            jobs["asked_live"].job_id,
            jobs["missing_live"].job_id,
        }
    )
    assert case.session.ranked_job_ids == expected_job_ids
    assert jobs["current_purged"].job_id not in case.session.ranked_job_ids
    if principal_kind in {"reader", "admin"} and build_shape == SHAPE:
        assert jobs["current_stored"].job_id in case.session.ranked_job_ids
        assert jobs["current_shared"].job_id in case.session.ranked_job_ids
    if principal_kind == "admin" and build_shape == SHAPE:
        assert not jobs["current_admin_only"].stored_visible
        assert not jobs["current_admin_only"].shared_visible
        assert jobs["current_admin_only"].job_id in case.session.ranked_job_ids
    if build_shape == SHAPE:
        assert jobs["stale_live"].job_id in case.session.ranked_job_ids
    assert [
        (row.publication.dataset_id, row.scored_run_count) for row in case.listing.rows
    ] == (
        [
            (
                current_publication,
                {"anonymous": 3, "reader": 4, "admin": 5}[principal_kind],
            ),
            (next_publication, 1),
            (empty_publication, 0),
        ]
        if build_shape == SHAPE
        else [
            (current_publication, 4),
            (next_publication, 1),
            (empty_publication, 0),
        ]
    )
    assert case.listing.total == 3


@pytest.mark.asyncio
async def test_taxonomy_filter_uses_live_publication_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Taxonomy ranking uses live job facts despite a current stored build."""
    case = await _run_home_ranking_case(
        monkeypatch,
        SHAPE,
        "anonymous",
        dataset_reads.PublicationFilters(domains=("finance_accounting",)),
    )
    current_publication, next_publication, empty_publication = case.publications
    live_jobs = _named(case.session.statements[0], CTE, "catalog_live_graded_jobs")

    assert _contains(
        live_jobs.element.whereclause,
        JobSubmission.kind == run_visibility.HARBOR_RUN_KIND,
    )
    assert "catalog_ranked_jobs" not in {
        getattr(node, "name", None) for node in _walk(case.session.statements[0])
    }
    assert case.session.ranked_job_ids == {
        case.jobs[name].job_id
        for name in (
            "current_ungraded",
            "current_shared",
            "stale_live",
            "asked_live",
            "missing_live",
        )
    }
    assert [
        (row.publication.dataset_id, row.scored_run_count) for row in case.listing.rows
    ] == [
        (next_publication, 3),
        (current_publication, 2),
        (empty_publication, 0),
    ]


async def _run_home_ranking_case(
    monkeypatch: pytest.MonkeyPatch,
    build_shape: str | None,
    principal_kind: str,
    filters: dataset_reads.PublicationFilters | None = None,
) -> _RankingCase:
    """Build the shared fake corpus and run its publication listing."""
    principal = (
        None
        if principal_kind == "anonymous"
        else Principal(
            user_id="ranking-reader",
            role=Role.ADMIN if principal_kind == "admin" else Role.CONTRIBUTOR,
        )
    )
    current_publication, next_publication, empty_publication = uuid4(), uuid4(), uuid4()
    publication_by_task: dict[UUID, UUID] = {}

    def job(
        dataset_id: UUID,
        *,
        current: bool = True,
        missing: bool = False,
        stored_graded: bool = True,
        stored_visible: bool = True,
        live_graded: bool = True,
        live_visible: bool = True,
        shared_visible: bool = False,
        purged: bool = False,
    ) -> _Job:
        """Create one fake Harbor run and assign its publication membership."""
        job_id, task_id = uuid4(), uuid4()
        run = _Job(
            job_id=job_id,
            task_id=task_id,
            row_job_id=None if missing else job_id,
            shape=SHAPE if current else "old-shape",
            stored_graded=stored_graded,
            stored_visible=stored_visible,
            live_graded=live_graded,
            live_visible=live_visible,
            shared_visible=shared_visible,
            purged=purged,
        )
        publication_by_task[task_id] = dataset_id
        return run

    current_stored = job(
        current_publication,
        stored_graded=True,
        live_graded=False,
        live_visible=False,
    )
    live_only_publication = (
        next_publication
        if filters is not None and filters.filters_tasks
        else current_publication
    )
    current_ungraded = job(
        live_only_publication,
        stored_graded=False,
        live_graded=True,
        live_visible=True,
    )
    current_shared = job(
        live_only_publication,
        stored_visible=False,
        live_graded=True,
        live_visible=True,
        shared_visible=True,
    )
    current_admin_only = job(
        current_publication,
        stored_visible=False,
        live_graded=False,
        live_visible=False,
    )
    current_purged = job(current_publication, purged=True)
    stale_live = job(
        current_publication,
        current=False,
        stored_graded=False,
        stored_visible=False,
        live_graded=True,
        live_visible=True,
    )
    asked_live = job(
        current_publication,
        stored_graded=False,
        stored_visible=False,
        live_graded=True,
        live_visible=True,
    )
    missing_live = job(next_publication, missing=True)
    stale_hidden_live = job(
        empty_publication,
        current=False,
        live_graded=True,
        live_visible=False,
    )
    asked_ungraded = job(
        empty_publication,
        stored_graded=True,
        live_graded=False,
        live_visible=True,
    )
    jobs = (
        current_stored,
        current_ungraded,
        current_shared,
        current_admin_only,
        current_purged,
        stale_live,
        asked_live,
        missing_live,
        stale_hidden_live,
        asked_ungraded,
    )
    asked_ids = {asked_live.job_id, asked_ungraded.job_id}
    publications = {
        current_publication: _Publication(current_publication, "alpha"),
        next_publication: _Publication(next_publication, "bravo"),
        empty_publication: _Publication(empty_publication, "charlie"),
    }
    datasets = {dataset_id: _Dataset() for dataset_id in publications}
    live_guards = (
        JobSubmission.job_id.in_({run.job_id for run in jobs if run.live_graded}),
        JobSubmission.job_id.in_({run.job_id for run in jobs if run.live_visible}),
        JobSubmission.kind == run_visibility.HARBOR_RUN_KIND,
        JobSubmission.purged_at.is_(None),
    )
    viewer_keys = sa.bindparam("viewer_keys", ["reader"])
    shared_guard = sa.column("shared_run_guard", sa.Boolean)
    evidence_guard = sa.column("evidence_guard", sa.Boolean)

    async def resolved_filters(
        filters: dataset_reads.PublicationFilters,
    ) -> dataset_reads.PublicationFilters:
        """Keep this mock read out of the independent catalog text index."""
        return filters

    def shared_runs(
        candidate: QueryViewer,
        lineage: CTE | None = None,
        *,
        stored: bool = False,
    ) -> ColumnElement[bool]:
        """Mark the signed-in stored live-shared visibility arm."""
        assert principal is not None
        viewer_id = candidate.user_id
        assert isinstance(viewer_id, sa.BindParameter)
        assert viewer_id.key == "catalog_rank_viewer_id"
        assert viewer_id.value is None
        assert not candidate.is_admin
        assert stored
        return shared_guard

    monkeypatch.setattr(dataset_reads, "with_text_counts", resolved_filters)
    monkeypatch.setattr(
        dataset_reads,
        "_ranking_viewer_keys",
        lambda principal: viewer_keys,
        raising=False,
    )
    monkeypatch.setattr(
        dataset_reads,
        "_scored_run_conditions",
        lambda principal: live_guards,
    )
    monkeypatch.setattr(dataset_reads, "live_shared_runs", shared_runs)
    monkeypatch.setattr(
        dataset_reads, "job_visible_to", lambda principal: evidence_guard
    )
    monkeypatch.setattr(
        dataset_reads, "job_evidence_allowed", lambda principal: evidence_guard
    )
    monkeypatch.setattr(
        dataset_reads,
        "_unfiltered_publication_rank",
        dataset_reads._unfiltered_publication_rank.__wrapped__,
    )
    session = _Session(
        jobs,
        asked_ids,
        publications,
        datasets,
        publication_by_task,
        live_guards,
        viewer_keys,
        principal,
        build_shape,
        shared_guard,
        evidence_guard,
    )

    listing = await dataset_reads.list_publications(
        session, principal, limit=10, offset=0, filters=filters
    )
    return _RankingCase(
        session=session,
        listing=listing,
        publications=(current_publication, next_publication, empty_publication),
        jobs={
            "current_stored": current_stored,
            "current_ungraded": current_ungraded,
            "current_shared": current_shared,
            "current_admin_only": current_admin_only,
            "current_purged": current_purged,
            "stale_live": stale_live,
            "asked_live": asked_live,
            "missing_live": missing_live,
            "stale_hidden_live": stale_hidden_live,
            "asked_ungraded": asked_ungraded,
        },
    )


def test_home_ranking_groups_runs_pins_family_and_deduplicates_membership() -> None:
    """Count per ran task, then pin its family before distinct membership."""
    statement = dataset_reads._publication_run_counts(None)
    jobs = _named(statement, CTE, "catalog_ranked_jobs")
    totals = _named(statement, CTE, "catalog_task_run_counts")
    families = _named(statement, CTE, "catalog_ranked_families")
    family_join = families.element.get_final_froms()[0]
    ran = family_join.left
    pins = _named(statement, Lateral, "catalog_ranked_pins")
    pin_select = pins.element.element
    pinned = pin_select.selected_columns[0].table.c
    members = _named(statement, Lateral, "catalog_ranked_members")
    member_select = members.element.element

    assert any(
        clause.compare(jobs.c.task_id) for clause in totals.element._group_by_clauses
    )
    assert _contains(family_join.onclause, totals.c.task_id == ran.c.task_id)
    assert all(
        _contains(pin_select.whereclause, condition)
        for condition in (
            pinned.org == families.c.org,
            pinned.name == families.c.name,
            pinned.version >= families.c.version,
        )
    )
    assert member_select._distinct
    assert _contains(
        member_select.whereclause,
        CanonicalDatasetTask.task_id == pins.c.task_id,
    )


@pytest.mark.asyncio
async def test_home_and_run_list_share_fallback_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both callers derive keys from the same defaults when the account is absent."""
    dataset_reads._unfiltered_publication_rank.cache_clear()
    principal = Principal(user_id="missing-reader", role=Role.CONTRIBUTOR)
    defaults = [
        "audience:public",
        "audience:signed_in",
        "user:missing-reader",
        "test:open",
    ]

    def fallback(reader: Principal | None) -> list[str]:
        """Return distinctive defaults to detect a caller that keeps its own copy."""
        assert reader == principal
        return defaults

    monkeypatch.setattr(run_visibility, "fallback_run_keys", fallback)
    monkeypatch.setattr(dataset_reads, "fallback_run_keys", fallback)
    session = AsyncMock()
    session.execute.return_value = Mock()
    session.execute.return_value.scalar_one_or_none.return_value = None
    assert await run_visibility.viewer_run_keys(session, principal) == defaults
    read_session = Mock()
    read_session.execute = AsyncMock(return_value=_Rows([]))
    await dataset_reads.list_publications(read_session, principal, limit=1, offset=0)
    statement = read_session.execute.await_args.args[0]
    params = read_session.execute.await_args.args[1]
    assert _contains(
        statement,
        RunListKey.key == sa.any_(_viewer_rank_key_array()),
    )
    assert params["catalog_rank_viewer_id"] == principal.user_id
    assert params["catalog_rank_fallback_keys"] == defaults


@pytest.mark.asyncio
async def test_unfiltered_home_ranking_reuses_one_select_per_audience(
    request: pytest.FixtureRequest,
) -> None:
    """Reuse each access shape across interleaved publication listings."""
    dataset_reads._unfiltered_publication_rank.cache_clear()
    request.addfinalizer(dataset_reads._unfiltered_publication_rank.cache_clear)
    reader = Principal(user_id="rank-viewer-alpha", role=Role.CONTRIBUTOR)
    other_reader = Principal(user_id="rank-viewer-bravo", role=Role.CONTRIBUTOR)
    operator = Principal(user_id="rank-operator", role=Role.ADMIN)
    audiences = (None, reader, operator, other_reader, reader, None, operator)
    dataset_ids = tuple(uuid4() for _ in audiences)
    counts = (3, 11, 5, 7, 2, 13, 17)
    result_rows: list[_Rows] = []
    for dataset_id, count in zip(dataset_ids, counts, strict=True):
        result_rows.extend(
            (
                _Rows([(dataset_id, count)]),
                _Rows(
                    [
                        (
                            _Publication(dataset_id, f"publication-{dataset_id}"),
                            _Dataset(),
                        )
                    ]
                ),
            )
        )
    session = Mock()
    session.execute = AsyncMock(side_effect=result_rows)

    listings = [
        await dataset_reads.list_publications(session, principal, limit=1, offset=0)
        for principal in audiences
    ]
    calls = session.execute.await_args_list
    ranking_calls = calls[::2]
    statements = [call.args[0] for call in ranking_calls]

    assert isinstance(statements[0], sa.sql.Select)
    assert statements[0] is statements[5]
    assert statements[1] is statements[3] is statements[4]
    assert statements[2] is statements[6]
    assert len({id(statement) for statement in statements}) == 3

    public_fresh = _named(statements[0], CTE, "catalog_ranked_jobs").element.selects[0]
    signed_in_fresh = _named(statements[1], CTE, "catalog_ranked_jobs").element.selects[
        0
    ]
    evidence_fresh = _named(statements[2], CTE, "catalog_ranked_jobs").element.selects[
        0
    ]
    public_fallback = sa.bindparam(
        "catalog_rank_fallback_keys", type_=sa.ARRAY(sa.Text), required=True
    )
    assert _contains(
        public_fresh.whereclause,
        RunListKey.key == sa.any_(public_fallback),
    )
    assert not _contains(public_fresh.whereclause, User.permissions)
    assert _contains(
        signed_in_fresh.whereclause,
        RunListKey.key == sa.any_(_viewer_rank_key_array()),
    )
    assert _contains(
        evidence_fresh.whereclause,
        JobSubmission.submitted_by
        == sa.bindparam(
            "catalog_rank_viewer_id", type_=User.user_id.type, required=True
        ),
    )
    assert not _contains(evidence_fresh.whereclause, RunListKey.key)

    assert [listing.rows[0].publication.dataset_id for listing in listings] == list(
        dataset_ids
    )
    assert [listing.rows[0].scored_run_count for listing in listings] == list(counts)

    expected_params = []
    for principal in audiences:
        params = {
            "catalog_rank_fallback_keys": run_visibility.fallback_run_keys(principal)
        }
        if principal is not None:
            params["catalog_rank_viewer_id"] = principal.user_id
        expected_params.append(params)
    actual_params = [call.args[1] for call in ranking_calls]
    assert actual_params == expected_params
    assert len({id(params) for params in actual_params}) == len(audiences)

    binds = [
        node
        for node in _walk(statements[1])
        if isinstance(node, sa.sql.elements.BindParameter)
    ]
    bind_by_name = {bind.key: bind for bind in binds}
    for name in ("catalog_rank_viewer_id", "catalog_rank_fallback_keys"):
        bind = bind_by_name[name]
        assert bind.required
        assert bind.value is None
        assert bind.callable is None

    compiled_defaults = statements[1].compile().params
    expression_data = repr((statements[1], compiled_defaults, [b.value for b in binds]))
    for principal in (reader, other_reader, operator):
        assert principal.user_id not in expression_data
        assert f"user:{principal.user_id}" not in expression_data
    for dataset_id in dataset_ids:
        assert str(dataset_id) not in expression_data
