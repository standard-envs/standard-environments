"""Leaderboard sources preserve version-independent task families."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_api.services import leaderboard_sources as subject

FIRST = UUID("00000000-0000-0000-0000-000000000001")
SECOND = UUID("00000000-0000-0000-0000-000000000002")
THIRD = UUID("00000000-0000-0000-0000-000000000003")


@pytest.mark.asyncio
async def test_any_version_uses_the_first_task_per_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later version cannot replace the first task chosen for its family."""
    rows = [(FIRST, "acme", "task"), (SECOND, "acme", "task"), (THIRD, "other", "task")]
    fetch = AsyncMock(return_value=rows)
    monkeypatch.setattr(subject, "fetch_rows", fetch)
    members = {
        str(task): "sha256:" + digit * 64
        for task, digit in zip((FIRST, SECOND, THIRD), "abc", strict=True)
    }
    session = SimpleNamespace()

    assert await subject.comparison_members(session, members, True) == {
        str(FIRST): '*["acme","task"]',
        str(THIRD): '*["other","task"]',
    }
    fetch.assert_awaited_once()
