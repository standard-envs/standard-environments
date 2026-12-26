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
    write = AsyncMock(return_value=True)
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
            # An owner whose read found no attempt is not stored by it.
            write.return_value = False
            assert await subject._store_gap(session, owner) is False


NO_CREATOR = ("dataset", UUID("00000000-0000-0000-0000-000000000001"), "")


@pytest.mark.asyncio
async def test_no_owners_to_look_up_reads_no_stored_totals() -> None:
    """With no owners asked about, none is stored and no statement runs."""
    session = MagicMock()
    session.execute = AsyncMock()

    assert await subject.stored_owners(session, []) == set()
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("creators", [[], [NO_CREATOR]], ids=["none", "unnamed"])
async def test_owners_with_no_creator_name_record_no_creator_state(
    creators: list[tuple[str, UUID, str]],
) -> None:
    """Only a named creator has a state row, so none writes no statement."""
    session = MagicMock()
    session.execute = AsyncMock()

    await subject._mark_creators_stored(session, creators)

    session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("creators", [[], [NO_CREATOR]], ids=["none", "unnamed"])
async def test_owners_with_no_creator_name_sync_no_private_totals(
    monkeypatch: pytest.MonkeyPatch, creators: list[tuple[str, UUID, str]]
) -> None:
    """With no named creator nothing is deleted, rebuilt or recorded."""
    session = MagicMock()
    session.execute = AsyncMock()
    private, store, mark = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(subject, "private_families", private)
    monkeypatch.setattr(subject, "store_owner_totals", store)
    monkeypatch.setattr(subject, "_mark_creators_stored", mark)

    await subject._sync_unstored_creators(session, creators)

    for touched in (session.execute, private, store, mark):
        touched.assert_not_awaited()
