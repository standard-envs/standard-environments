"""Doubles for the score drain's tests: a session with the sync side the drain reads, a
clock that only moves when a test moves it, and a recorder for SQLAlchemy's events."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from session_reads_support import _db

from ge_api.services import score_projection


class Clock:
    """A monotonic clock reading `now`, which a test advances."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """The current reading."""
        return self.now


class Transaction:
    """One open (nested) transaction; timing frames are keyed by it, by identity."""

    def __init__(self, parent: Transaction | None = None) -> None:
        """Open under *parent*, None for the root."""
        self.parent = parent


# Review finding shown invalid: SQLAlchemy's `SessionTransaction.commit` dispatches
# after_commit before it closes a savepoint, so a released savepoint is still the
# nested transaction when `commit_drain_timings` runs, as this fake keeps it.
class SyncSession:
    """The sync session a drain's timing frames read: its info and open transactions."""

    def __init__(self) -> None:
        """Open the root transaction with no savepoint."""
        self.info: dict[str, Any] = {}
        self.root = Transaction()
        self.nested: list[Transaction] = []

    def get_transaction(self) -> Transaction:
        """The root transaction."""
        return self.root

    def get_nested_transaction(self) -> Transaction | None:
        """The innermost open savepoint, None when only the root is open."""
        return self.nested[-1] if self.nested else None

    def savepoint(self) -> Transaction:
        """Open a savepoint under the current innermost transaction."""
        opened = Transaction(self.get_nested_transaction() or self.root)
        self.nested.append(opened)
        return opened


def _clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Give the score projection module a clock the test moves, never the global one."""
    clock = Clock()
    monkeypatch.setattr(
        score_projection, "time", SimpleNamespace(monotonic=clock), raising=True
    )
    return clock


def _lines(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """The mock standing in for the drain's timing logger; `.info` records each line."""
    logger = Mock()
    monkeypatch.setattr(score_projection, "_drain_line", logger)
    return logger


def _session(**reads: Any) -> Any:
    """The column-keyed session double with the sync session and connection a drain
    takes, its `info` the sync session's own as on a real `AsyncSession`."""
    session = _db(**reads)
    session.sync_session = SyncSession()
    session.info = session.sync_session.info
    session.sync_connection = SimpleNamespace(engine=SimpleNamespace())
    session.connection = AsyncMock(
        return_value=SimpleNamespace(sync_connection=session.sync_connection)
    )
    return session


def _events(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Record `sa.event.listen` and `remove` calls as (target, name, callback)."""
    seen = SimpleNamespace(listened=[], removed=[])
    monkeypatch.setattr(
        sa.event, "listen", lambda *args: seen.listened.append(args), raising=True
    )
    monkeypatch.setattr(
        sa.event, "remove", lambda *args: seen.removed.append(args), raising=True
    )
    return seen


def _named(calls: list[tuple[Any, ...]]) -> dict[str, tuple[Any, ...]]:
    """The recorded (target, name, callback) calls keyed by event name."""
    return {call[1]: call for call in calls}


def _queued(queue_id: int, job_id: Any = None, **fields: Any) -> SimpleNamespace:
    """One queue row: a task change of acme/task when *job_id* is None, as the drain
    reads it."""
    return SimpleNamespace(
        **{
            "queue_id": queue_id,
            "task_org": "acme",
            "task_name": "task",
            "job_id": job_id,
            "queued_by_insert": False,
            "drain_only": False,
            **fields,
        }
    )
