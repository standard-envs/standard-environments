"""A jobs target's lookups bind the ids once, as one array."""

import contextlib
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import asyncpg

from ge_api.analysis_targets import AnalysisTarget
from ge_api.services.analyses import (
    AnalysisTargetMissing,
    AnalysisTargetSpec,
    list_analyses,
    resolve_target,
)
from ge_core.ports.identity import Principal, Role

_JOBS = 362


class _Rows(list[object]):
    """The result a session read gives: nothing, and iterable as `scalars` is."""

    def all(self) -> list[object]:
        """No rows."""
        return []


class _RecordingSession:
    """A session that keeps each statement it is given and returns no rows."""

    def __init__(self) -> None:
        self.statements: list[sa.Executable] = []

    async def scalars(self, statement: sa.Executable) -> _Rows:
        """Record *statement* and answer with nothing."""
        self.statements.append(statement)
        return _Rows()

    async def scalar(self, statement: sa.Executable) -> None:
        """Record *statement* and answer with nothing."""
        self.statements.append(statement)
        return None

    async def execute(self, statement: sa.Select, values: object = None) -> _Rows:
        """Record *statement* with its *values* and answer with nothing."""
        self.statements.append(statement.params(values or {}))
        return _Rows()


def _ids_in_arrays(statement: sa.Executable) -> int:
    """Ids bound inside array parameters; an expanding IN list contributes none."""
    compiled = statement.compile(dialect=asyncpg.dialect())
    return sum(
        len(value)
        for value in compiled.construct_expanded_state().parameters.values()
        if isinstance(value, list)
    )


def _jobs(count: int) -> tuple[UUID, ...]:
    """A jobs target of *count* ids."""
    return tuple(uuid4() for _ in range(count))


async def _array_ids(count: int, *, shared_read: bool) -> int:
    """Ids the job lookup binds in arrays for a target of *count* jobs."""
    session = _RecordingSession()
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=_jobs(count))
    caller = Principal(user_id="contributor", role=Role.CONTRIBUTOR)
    with contextlib.suppress(AnalysisTargetMissing):
        await resolve_target(session, spec, caller, shared_read=shared_read)
    return sum(_ids_in_arrays(statement) for statement in session.statements)


@pytest.mark.asyncio
async def test_resolving_a_jobs_target_binds_the_ids_once() -> None:
    """The job lookup binds its ids as one array, not one parameter per id."""
    # Resolving full submissions still uses separate job and sharing queries.
    assert await _array_ids(_JOBS, shared_read=True) == 2 * _JOBS


@pytest.mark.asyncio
async def test_listing_a_jobs_target_binds_the_ids_once() -> None:
    """The analysis lookup binds its ids as one array, not one parameter per id."""

    async def listed(
        session: _RecordingSession, spec: AnalysisTargetSpec, caller: Principal
    ) -> None:
        """List with no limit, as the row read does."""
        await list_analyses(session, spec, caller, limit=None)

    session = _RecordingSession()
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=_jobs(_JOBS))
    caller = Principal(user_id="contributor", role=Role.CONTRIBUTOR)
    await listed(session, spec, caller)
    assert sum(_ids_in_arrays(statement) for statement in session.statements) == _JOBS


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
@pytest.mark.usefixtures("unpinned")
async def test_history_checks_only_requested_job_ids(role: Role) -> None:
    """Check submission kind, ownership and shared lineage in one keyed ID query."""
    from fastapi import HTTPException

    from ge_api.routers.analyses import _target

    session = _RecordingSession()
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=_jobs(_JOBS))
    with pytest.raises(HTTPException) as exc:
        await _target(
            session, spec, Principal(user_id="reader", role=role), shared_read=True
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == f"no job {spec.job_ids[0]}"
    [statement] = session.statements
    assert list(statement.selected_columns.keys()) == ["job_id"]
    assert _ids_in_arrays(statement) == _JOBS
    compiled = statement.compile(dialect=asyncpg.dialect())
    sql = str(compiled)
    assert "harbor_run" in compiled.params.values()
    assert "unnest(" in sql
    assert "shared_source_trial" in sql
    assert "job_submissions.submitted_by =" in sql
    assert ("skill_overlay" in compiled.params.values()) == (role == Role.ADMIN)


@pytest.mark.parametrize("comparisons", [False, True])
async def test_history_limits_both_lineage_origins_to_report_jobs(
    monkeypatch, comparisons
):
    """Check every job of an overlapping report, including jobs outside the request."""
    from ge_api.db.tables import AnalysisJob
    from ge_api.services import analyses, run_group_visibility
    from ge_api.services.benchmark_access import shared_job

    candidates = []

    def record(*args, **kwargs):
        """Capture each lineage seed while building the actual predicates."""
        candidates.append(kwargs.get("candidate_job_ids"))
        return shared_job(*args, **kwargs)

    monkeypatch.setattr(analyses, "shared_job", record)
    monkeypatch.setattr(run_group_visibility, "shared_job", record)
    session = _RecordingSession()
    await list_analyses(
        session,
        AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=_jobs(1)),
        Principal(user_id="viewer", role=Role.CONTRIBUTOR),
        limit=1,
        comparisons=comparisons,
    )
    assert len(candidates) == 1
    for seed in candidates:
        assert isinstance(seed, sa.Select)
        assert seed.compare(sa.select(AnalysisJob.job_id).correlate(None))
