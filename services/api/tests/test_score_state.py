"""A page's score banner says updating or stale from its tasks' queue rows."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.score_state import scores_state


def _session(*rows: tuple[object, bool, bool]) -> AsyncSession:
    """A session whose one read returns *rows*: (task_id, queued, failed) per task."""
    # Review (PR 3270), shown invalid: the `task_id = ANY(...)` filter is SQL, and
    # STA-264 asserts no SQL text, so only a database could pin it; the rows are the
    # requested tasks', as the query returns them.
    return cast(AsyncSession, SimpleNamespace(execute=AsyncMock(return_value=rows)))


async def test_scores_are_updating_when_any_task_has_a_change_waiting() -> None:
    """One task with a queued change makes the page updating, and not stale."""
    quiet, waiting = uuid4(), uuid4()
    session = _session((quiet, False, False), (waiting, True, False))
    assert await scores_state(session, [quiet, waiting]) == (True, False)


async def test_scores_are_stale_when_any_task_has_a_failed_projection() -> None:
    """One task whose projection failed makes the page stale, and not updating."""
    quiet, failed = uuid4(), uuid4()
    session = _session((quiet, False, False), (failed, False, True))
    assert await scores_state(session, [quiet, failed]) == (False, True)


async def test_scores_are_current_when_no_task_has_queue_rows() -> None:
    """No queue row on any task, or no task at all, is neither updating nor stale."""
    task = uuid4()
    assert await scores_state(_session(), []) == (False, False)
    assert await scores_state(_session((task, False, False)), [task]) == (False, False)
