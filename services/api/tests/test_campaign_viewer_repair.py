"""Resumable repair of the sparse campaign viewer projection."""

from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from ge_api.services.campaign_viewer_repair import repair_campaign_viewers


async def test_failed_commit_does_not_report_a_cursor() -> None:
    """A failed transaction must be replayed from the previous cursor."""
    campaign_id = UUID("00000000-0000-0000-0000-000000000001")
    session = MagicMock()
    session.scalar = AsyncMock(return_value=campaign_id)
    session.execute = AsyncMock()
    session.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    sessionmaker = MagicMock(return_value=session)
    emitted: list[tuple[UUID, int]] = []

    with pytest.raises(RuntimeError, match="commit failed"):
        await repair_campaign_viewers(
            sessionmaker, emit=lambda *row: emitted.append(row)
        )

    assert emitted == []


async def test_cursor_is_emitted_after_commit_and_used_to_resume() -> None:
    """A committed campaign advances the cursor for the next selection."""
    from ge_api.services.campaign_viewer_repair import NEXT_CAMPAIGN

    campaign_id = UUID("00000000-0000-0000-0000-000000000001")
    session = MagicMock()
    session.scalar = AsyncMock(side_effect=[campaign_id, 3, None])
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    events: list[tuple[UUID, int]] = []

    def emit(cursor: UUID, count: int) -> None:
        """Capture a cursor only after the commit completed."""
        session.commit.assert_awaited_once()
        events.append((cursor, count))

    await repair_campaign_viewers(MagicMock(return_value=session), emit=emit)

    assert events == [(campaign_id, 3)]
    assert session.scalar.await_args_list[-1].args == (
        NEXT_CAMPAIGN,
        {"after": campaign_id},
    )


async def test_dry_run_uses_read_only_transaction_and_never_commits() -> None:
    """Dry run sets its transaction read only and rolls it back after reading."""
    campaign_id = UUID("00000000-0000-0000-0000-000000000001")
    session = MagicMock()
    session.execute = AsyncMock()
    session.scalar = AsyncMock(side_effect=[campaign_id, 2, None])
    session.rollback = AsyncMock()
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    events: list[tuple[UUID, int]] = []

    await repair_campaign_viewers(
        MagicMock(return_value=session),
        dry_run=True,
        emit=lambda *row: events.append(row),
    )

    assert all(
        str(call.args[0]) == "SET TRANSACTION READ ONLY"
        for call in session.execute.await_args_list
    )
    assert session.execute.await_count == 2
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()
    assert events == [(campaign_id, 2)]


async def test_audit_uses_one_repeatable_read_read_only_transaction() -> None:
    """Audit keeps both difference counts in one read-only snapshot."""
    from ge_api.services.campaign_viewer_repair import (
        AUDIT_QUERY,
        audit_campaign_viewers,
    )

    result = MagicMock()
    result.one.return_value = (2, 3)
    session = MagicMock()
    session.execute = AsyncMock(side_effect=[None, result])

    assert await audit_campaign_viewers(session) == (2, 3)
    statements = session.execute.await_args_list
    assert (
        str(statements[0].args[0])
        == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    )
    assert statements[1].args[0] is AUDIT_QUERY
    assert len(statements) == 2
