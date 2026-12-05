"""Model setup marks and stale-build checks without a database."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import leaderboard_model_refresh as subject

SETUP = UUID("00000000-0000-0000-0000-000000000010")
BOARD = UUID("00000000-0000-0000-0000-000000000020")
STAMP = datetime(2026, 1, 1, tzinfo=UTC)
FIRST = "00000000-0000-0000-0000-000000000001"
SECOND = "00000000-0000-0000-0000-000000000002"
THIRD = "00000000-0000-0000-0000-000000000003"
MISSING = "00000000-0000-0000-0000-000000000004"


def test_setup_families_preserves_fixed_empty_and_following_selections() -> None:
    """An old missing family and a following setup both require current members."""
    saved = {
        "task_ids": [FIRST, SECOND, THIRD],
        "task_families": {
            FIRST: ["org", "one"],
            SECOND: ["org", "two"],
            THIRD: ["org", "one"],
        },
    }
    assert subject.setup_families(saved) == {("org", "one"), ("org", "two")}
    assert subject.setup_families({"task_ids": []}) == set()
    assert subject.setup_families(saved | {"follows_members": True}) is None
    assert subject.setup_families(saved | {"task_ids": [MISSING]}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("why", [subject.DATA, subject.SCORE])
async def test_mark_setups_holds_scores_but_marks_data_dirty(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """A running score marks the board without dirtying its saved setup."""
    monkeypatch.setattr(subject, "reach", Mock())
    setup_boards = AsyncMock(return_value=[BOARD])
    mark_boards = AsyncMock()
    monkeypatch.setattr(subject, "setup_boards", setup_boards)
    monkeypatch.setattr(subject, "mark_boards", mark_boards)
    rows = SimpleNamespace(all=Mock())
    session = SimpleNamespace(scalars=AsyncMock(return_value=rows))
    changes = [("org", "task", ["cfg"])]

    await subject.mark_setups(session, "benchmark", [SETUP], why, changes)

    setup_boards.assert_awaited_once_with(session, "benchmark", [SETUP])
    mark_boards.assert_awaited_once_with(session, [BOARD], why, changes)
    if why == subject.SCORE:
        session.scalars.assert_not_awaited()
    else:
        session.scalars.assert_awaited_once()
        compiled = session.scalars.await_args.args[0].compile(
            dialect=postgresql.dialect()
        )
        sql = str(compiled)
        assert "UPDATE leaderboard_model_settings" in sql
        assert "dirty=" in sql and "updated_at=clock_timestamp()" in sql
        assert compiled.params["dirty"] is True
        rows.all.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("damage", "expected", "reads"),
    [
        ("missing-definition", False, 0),
        ("missing-settings", False, 1),
        ("settings-stamp", False, 1),
        ("board-stamp", False, 2),
        ("page-digest", False, 2),
        ("definition", False, 2),
        ("none", True, 2),
    ],
)
async def test_setup_write_requires_the_snapshot_to_still_match(
    monkeypatch: pytest.MonkeyPatch, damage: str, expected: bool, reads: int
) -> None:
    """No stale definition, settings stamp or board page may be published."""
    snapshot = subject.SetupBuildSnapshot(
        kind="benchmark",
        definition_digest=None
        if damage == "missing-definition"
        else "sha256:" + "a" * 64,
        settings_computed_at=STAMP,
        board_computed_at=STAMP,
        page_digest="a" * 64,
    )
    settings = (
        None
        if damage == "missing-settings"
        else (STAMP + timedelta(seconds=1) if damage == "settings-stamp" else STAMP,)
    )
    board = (
        STAMP + timedelta(seconds=1) if damage == "board-stamp" else STAMP,
        "b" * 64 if damage == "page-digest" else "a" * 64,
    )
    responses = [
        SimpleNamespace(one_or_none=Mock(return_value=value))
        for value in (settings, board)
    ]
    session = SimpleNamespace(execute=AsyncMock(side_effect=responses))
    lock = AsyncMock()
    digest = AsyncMock(
        return_value="sha256:" + "b" * 64
        if damage == "definition"
        else "sha256:" + "a" * 64
    )
    monkeypatch.setattr(subject, "lock_setup", lock)
    monkeypatch.setattr(subject, "setup_definition_digest", digest)

    assert await subject.lock_and_verify_setup(session, SETUP, snapshot) is expected
    lock.assert_awaited_once_with(session, SETUP)
    assert session.execute.await_count == reads
    if damage in {"definition", "none"}:
        assert digest.await_args_list == [call(session, SETUP)]
    else:
        digest.assert_not_awaited()
