"""PostgreSQL row lock requested when finishing an import or linking a benchmark."""

from unittest.mock import AsyncMock, call
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.repo_imports import _lock_source


@pytest.mark.parametrize("source_id", [UUID(int=1), UUID(int=2)])
async def test_repo_import_lock_waits_on_the_named_source_row(source_id: UUID) -> None:
    """Request a waiting lock on one source in the caller's transaction."""
    session = AsyncMock(spec=AsyncSession)

    await _lock_source(session, source_id)

    session.execute.assert_awaited_once()
    (statement,) = session.execute.await_args.args
    assert session.mock_calls == [call.execute(statement)]
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    select, where = " ".join(sql.split()).split(" WHERE ")
    predicate, _, lock = where.partition(" FOR ")
    assert select == "SELECT repo_sources.source_id FROM repo_sources"
    assert predicate == f"repo_sources.source_id = '{source_id}'"
    assert lock == "UPDATE"
