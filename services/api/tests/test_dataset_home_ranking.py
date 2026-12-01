"""Mock-read regression tests for stored home-ranking eligibility."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CTE, Lateral, Subquery

from ge_api.db.tables import JobSubmission, RunListAsk, RunListKey, RunListRow
from ge_api.services import dataset_reads
from ge_api.services.run_list_rows import SHAPE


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
    ) -> None:
        """Store fixture rows and expected guard expressions."""
        self.jobs = jobs
        self.asked_ids = asked_ids
        self.publications = publications
        self.datasets = datasets
        self.publication_by_task = publication_by_task
        self.live_guards = live_guards
        self.viewer_keys = viewer_keys
        self.ranked_job_ids: set[UUID] = set()
        self.statements: list[sa.Executable] = []
        self._ordered_ids: list[UUID] = []

    def _eligible_jobs(self, statement: sa.Executable) -> list[_Job]:
        """Guard the real arm wiring, then apply it to fake run rows."""
        ranked = _named(statement, CTE, "catalog_ranked_jobs")
        fresh = ranked.element.selects[0]
        pending = _named(ranked, CTE, "catalog_pending_jobs")
        live = _named(ranked, Lateral, "catalog_pending_eligible")
        live_select = live.element
        if isinstance(live_select, Subquery):
            live_select = live_select.element

        current = sa.and_(
            RunListRow.job_id.is_not(None),
            RunListRow.shape == SHAPE,
            JobSubmission.job_id.not_in(sa.select(RunListAsk.job_id)),
        )
        assert _contains(fresh.whereclause, current)
        assert _contains(pending.element.whereclause, current.is_not(True))
        assert _contains(fresh.whereclause, RunListRow.graded.is_(True))
        assert _contains(fresh.whereclause, RunListKey.job_id == RunListRow.job_id)
        assert _contains(fresh.whereclause, RunListKey.key == sa.any_(self.viewer_keys))
        assert all(
            _contains(live_select.whereclause, guard) for guard in self.live_guards
        )

        eligible = []
        for job in self.jobs:
            current_row = (
                job.row_job_id is not None
                and job.shape == SHAPE
                and job.job_id not in self.asked_ids
            )
            stored_ok = job.stored_graded and job.stored_visible
            live_ok = job.live_graded and job.live_visible
            if (current_row and stored_ok) or (not current_row and live_ok):
                eligible.append(job)
        self.ranked_job_ids = {job.job_id for job in eligible}
        return eligible

    async def execute(self, statement: sa.Executable) -> _Rows:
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
        return _Rows(
            [
                (self.publications[dataset_id], self.datasets[dataset_id])
                for dataset_id in self._ordered_ids
            ]
        )


@pytest.mark.asyncio
async def test_home_ranking_uses_stored_current_rows_and_live_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Current jobs use stored facts; pending jobs use live grade and visibility."""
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
        )
        publication_by_task[task_id] = dataset_id
        return run

    current_stored = job(
        current_publication,
        stored_graded=True,
        live_graded=False,
        live_visible=False,
    )
    current_ungraded = job(
        current_publication,
        stored_graded=False,
        live_graded=True,
        live_visible=True,
    )
    current_private = job(
        current_publication,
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
        current_private,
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
    )
    viewer_keys = sa.bindparam("viewer_keys", ["reader"])

    async def resolved_filters(
        filters: dataset_reads.PublicationFilters,
    ) -> dataset_reads.PublicationFilters:
        """Keep this mock read out of the independent catalog text index."""
        return filters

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
    session = _Session(
        jobs,
        asked_ids,
        publications,
        datasets,
        publication_by_task,
        live_guards,
        viewer_keys,
    )

    listing = await dataset_reads.list_publications(session, None, limit=10, offset=0)

    assert len(session.statements) == 2
    assert session.ranked_job_ids == {
        current_stored.job_id,
        asked_live.job_id,
        missing_live.job_id,
    }
    assert [
        (row.publication.dataset_id, row.scored_run_count) for row in listing.rows
    ] == [
        (current_publication, 2),
        (next_publication, 1),
        (empty_publication, 0),
    ]
    assert listing.total == 3
