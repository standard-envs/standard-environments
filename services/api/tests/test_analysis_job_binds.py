"""A jobs target's lookups bind the ids once, as one array."""

import contextlib
from collections.abc import Callable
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

    async def execute(self, statement: sa.Executable) -> _Rows:
        """Record *statement* and answer with nothing."""
        self.statements.append(statement)
        return _Rows()


def _per_id(statement: sa.Executable) -> int:
    """Ids the asyncpg driver binds one parameter each, from expanding IN lists."""
    compiled = statement.compile(dialect=asyncpg.dialect())
    return sum(
        len(value)
        for value in compiled.construct_expanded_state().parameters.values()
        if isinstance(value, list)
    )


def _jobs(count: int) -> tuple[UUID, ...]:
    """A jobs target of *count* ids."""
    return tuple(uuid4() for _ in range(count))


async def _per_id_of(
    reader: Callable[[_RecordingSession, AnalysisTargetSpec, Principal], object],
    count: int,
) -> int:
    """The per-id parameters *reader* binds for a target of *count* jobs."""
    session = _RecordingSession()
    spec = AnalysisTargetSpec(kind=AnalysisTarget.JOBS, job_ids=_jobs(count))
    caller = Principal(user_id="contributor", role=Role.CONTRIBUTOR)
    with contextlib.suppress(AnalysisTargetMissing):
        await reader(session, spec, caller)
    return sum(_per_id(statement) for statement in session.statements)


@pytest.mark.asyncio
async def test_resolving_a_jobs_target_binds_the_ids_once() -> None:
    """The job lookup binds its ids as one array, not one parameter per id."""
    assert await _per_id_of(resolve_target, _JOBS) == _JOBS


@pytest.mark.asyncio
async def test_listing_a_jobs_target_binds_the_ids_once() -> None:
    """The analysis lookup binds its ids as one array, not one parameter per id."""

    async def listed(
        session: _RecordingSession, spec: AnalysisTargetSpec, caller: Principal
    ) -> None:
        """List with no limit, as the row read does."""
        await list_analyses(session, spec, caller, limit=None)

    assert await _per_id_of(listed, _JOBS) == _JOBS
