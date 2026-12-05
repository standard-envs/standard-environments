"""Stored totals failures do not prevent later owners from being synchronized."""

from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID

import pytest

from ge_api.services import leaderboard_totals as subject


@pytest.mark.asyncio
async def test_sync_pending_reports_first_failure_and_continues_to_later_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each owner gets a lock and attempt, even after a previous owner fails."""
    owners = [
        ("dataset", UUID("00000000-0000-0000-0000-000000000001"), ""),
        ("dataset", UUID("00000000-0000-0000-0000-000000000002"), "creator"),
        ("dataset", UUID("00000000-0000-0000-0000-000000000003"), ""),
    ]
    session = MagicMock()
    session.begin.return_value.__aenter__ = AsyncMock()
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=False)
    sessions = MagicMock(return_value=context)
    failure = RuntimeError("first failure")
    lock = AsyncMock()
    store = AsyncMock(side_effect=[failure, True, RuntimeError("later failure")])
    monkeypatch.setattr(subject, "lock_owners", lock)
    monkeypatch.setattr(subject, "_store_gap", store)

    completed, error = await subject._sync_pending(sessions, owners, "test")

    assert completed == 1
    assert error is failure
    assert lock.await_args_list == [call(session, [owner[1]]) for owner in owners]
    assert store.await_args_list == [call(session, owner) for owner in owners]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "creator,stored", [("", True), ("", False), ("alice", True), ("alice", False)]
)
async def test_store_gap_only_writes_unstored_owner_or_creator(
    monkeypatch: pytest.MonkeyPatch, creator: str, stored: bool
) -> None:
    """A stored owner stays unchanged; an unstored creator takes the private sync."""
    owner = ("dataset", UUID("00000000-0000-0000-0000-000000000001"), creator)
    session = MagicMock()
    owners = AsyncMock(return_value={owner} if stored else set())
    creators = AsyncMock(return_value={owner} if stored else set())
    write = AsyncMock()
    sync = AsyncMock()
    monkeypatch.setattr(subject, "stored_owners", owners)
    monkeypatch.setattr(subject, "stored_creators", creators)
    monkeypatch.setattr(subject, "store_owner_totals", write)
    monkeypatch.setattr(subject, "_sync_unstored_creators", sync)

    assert await subject._store_gap(session, owner) is (not stored)
    if creator:
        creators.assert_awaited_once_with(session, [owner])
        owners.assert_not_awaited()
        write.assert_not_awaited()
        if stored:
            sync.assert_not_awaited()
        else:
            sync.assert_awaited_once_with(session, [owner])
    else:
        owners.assert_awaited_once_with(session, [owner])
        creators.assert_not_awaited()
        sync.assert_not_awaited()
        if stored:
            write.assert_not_awaited()
        else:
            write.assert_awaited_once_with(session, owner, None)
