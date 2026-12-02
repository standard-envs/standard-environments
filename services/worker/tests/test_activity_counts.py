"""Unit tests for worker Activity count maintenance commit guard."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from ge_worker.service import JobService


def _make_service(session: AsyncMock) -> JobService:
    """Build a minimal `JobService` wired to *session* without running `__init__`."""
    svc = JobService.__new__(JobService)

    @asynccontextmanager
    async def sessionmaker():
        """Yield the single mocked session."""
        yield session

    svc._sessionmaker = sessionmaker  # type: ignore[assignment]
    return svc


@pytest.mark.asyncio
async def test_maintain_activity_counts_skips_commit_when_idle() -> None:
    """Idle worker ticks return 0 without issuing a commit."""
    session = AsyncMock()
    svc = _make_service(session)

    with patch(
        "ge_worker.service.fold_and_prune_activity_counts",
        new=AsyncMock(return_value=0),
    ) as maintain:
        changed = await svc.maintain_activity_counts()

    assert changed == 0
    maintain.assert_awaited_once_with(session)
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_maintain_activity_counts_commits_when_changed() -> None:
    """Dirty worker ticks commit once deltas were folded or buckets pruned."""
    session = AsyncMock()
    svc = _make_service(session)

    with patch(
        "ge_worker.service.fold_and_prune_activity_counts",
        new=AsyncMock(return_value=5),
    ) as maintain:
        changed = await svc.maintain_activity_counts()

    assert changed == 5
    maintain.assert_awaited_once_with(session)
    session.commit.assert_awaited_once()
