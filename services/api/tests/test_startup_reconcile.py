"""The startup drift scan's statement limit (STA-441)."""

from __future__ import annotations

import pathlib
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import startup_reconcile


class _Connection:
    """A pinned connection that records its statements and transaction ends in order."""

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.events: list[str] = []

    async def __aenter__(self) -> _Connection:
        """Enter the connection's context."""
        return self

    async def __aexit__(self, *_args: object) -> bool:
        """Leave the connection's context."""
        return False

    async def scalar(self, statement: Any) -> bool:
        """Record *statement* and grant the advisory lock."""
        self.events.append(_sql(statement))
        return True

    async def execute(self, statement: Any) -> None:
        """Record *statement*."""
        self.events.append(_sql(statement))

    async def scalars(self, _statement: Any) -> SimpleNamespace:
        """Record the drift scan; it finds nothing."""
        self.events.append("scan")
        return SimpleNamespace(all=lambda: [])

    async def rollback(self) -> None:
        """Record a rollback."""
        self.events.append("rollback")

    async def commit(self) -> None:
        """Record a commit."""
        self.events.append("commit")


def _sql(statement: Any) -> str:
    """*statement* compiled for Postgres with its literals inlined."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lock_name", "limit"),
    [
        ("ge.canonical_task_counts.startup", "60000ms"),
        ("ge.custom_member_counts.startup", "60000ms"),
        ("ge.publication_ranking.startup", "3600000ms"),
        ("ge.publication_current.startup", "3600000ms"),
    ],
)
async def test_the_drift_scan_runs_under_its_pass_limit_local_to_its_transaction(
    lock_name: str, limit: str
) -> None:
    """Each pass's limit is set after the lock and before the scan, transaction-local
    (`true`), so the rollback ending the scan leaves the pooled connection unlimited."""
    connection = _Connection()
    sessions = SimpleNamespace(kw={"bind": SimpleNamespace(connect=lambda: connection)})
    await startup_reconcile.run_startup_reconcile_pass(
        sessions,  # type: ignore[arg-type]
        caller="test",
        lock_name=lock_name,
        drift_stmt=sa.select(sa.literal(1)),
        repair=AsyncMock(return_value=0),
    )
    lock, set_limit, scan, end = connection.events[:4]
    assert "pg_try_advisory_lock" in lock
    assert f"SELECT set_config('statement_timeout', '{limit}', true)" in set_limit
    assert (scan, end) == ("scan", "rollback")


def test_every_startup_pass_has_exactly_one_limit_row() -> None:
    """The lock names the source passes in and the limit rows are the same set, so a
    new pass cannot start without a limit and no row outlives its pass."""
    source = pathlib.Path(startup_reconcile.__file__).parent.parent
    passed = {
        name
        for path in source.rglob("*.py")
        for name in re.findall(r'lock_name="([^"]+)"', path.read_text())
    }
    assert passed == set(startup_reconcile.SCAN_TIME_LIMITS_MS)
