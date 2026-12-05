"""Evidence parts preserve page identity, completeness and scores."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import leaderboard_evidence_parts as subject

PAGE = UUID("00000000-0000-0000-0000-000000000010")
BOARD = UUID("00000000-0000-0000-0000-000000000020")
KEY = '["pageEvidence", "00000000-0000-0000-0000-000000000010", "config-a"]'


def _row(evidence: list[dict[str, object]]) -> dict[str, object]:
    """A serialized Standard leaderboard row with one completed round."""
    return {
        "configuration_id": "config-a",
        "completed_rounds": 1,
        "next_round_covered_tasks": 2,
        "evidence": evidence,
    }


def test_split_moves_evidence_and_averages_only_the_next_round() -> None:
    """The saved part identifies its page and the displayed next round."""
    evidence = [
        {"round_number": 1, "score": 0.9},
        {"round_number": 2, "score": 0.2},
        {"round_number": 2, "score": 0.8},
        {"round_number": 3, "score": 0.1},
    ]
    row = _row(evidence)
    page = {"items": [row], "incomplete": []}

    parts = subject.split_evidence(page, PAGE)

    assert len(parts) == 1
    assert (parts[0].part, parts[0].content) == (KEY, evidence)
    assert "evidence" not in row
    assert row["evidence_part"] == KEY
    assert row["evidence_count"] == 4
    assert row["next_round_score"] == pytest.approx(0.5)
    assert (
        row["evidence_digest"]
        == "e88d3a2a66d7032960578372845a776a2dd35375cb5218bc764b56a172affd36"
    )


def test_split_rejects_two_different_payloads_with_the_same_identity() -> None:
    """A duplicate part cannot silently replace another row's evidence."""
    first = _row([{"round_number": 1, "score": 0.1}])
    second = _row([{"round_number": 1, "score": 0.9}])
    with pytest.raises(ValueError, match="conflicting evidence"):
        subject.split_evidence({"items": [first], "incomplete": [second]}, PAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["missing-page", "wrong-key", "missing", "digest", "type", "count"]
)
async def test_restore_refuses_incomplete_or_mismatched_parts(damage: str) -> None:
    """A broken part never publishes a partial evidence list."""
    row = {
        "configuration_id": "config-a",
        "evidence_part": KEY,
        "evidence_count": 1,
        "evidence_digest": "expected",
    }
    page = {"items": [row], "incomplete": []}
    before = deepcopy(page)
    parts = {KEY: {"digest": "expected", "content": [{"score": 0.5}]}}
    page_id = PAGE
    if damage == "missing-page":
        page_id = None
    elif damage == "wrong-key":
        row["evidence_part"] = '["pageEvidence", "another-page", "config-a"]'
        before = deepcopy(page)
    elif damage == "missing":
        parts = {}
    elif damage == "digest":
        parts[KEY]["digest"] = "stale"
    elif damage == "type":
        parts[KEY]["content"] = {"score": 0.5}
    else:
        row["evidence_count"] = 2
        before = deepcopy(page)
    session = SimpleNamespace(execute=AsyncMock())

    assert (
        await subject.restore_evidence(session, BOARD, page, page_id, parts=parts)
        is False
    )
    assert page == before
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_restore_keeps_inline_rows_and_restores_both_page_sections() -> None:
    """Named evidence is restored without replacing already-inline evidence."""
    evidence = [{"round_number": 1, "score": 0.7}]
    row = _row(evidence)
    part = subject.split_evidence({"items": [row], "incomplete": []}, PAGE)[0]
    inline = {"configuration_id": "inline", "evidence": [{"score": 0.3}]}
    page = {"items": [inline], "incomplete": [row]}
    session = SimpleNamespace(execute=AsyncMock())

    assert (
        await subject.restore_evidence(
            session,
            BOARD,
            page,
            PAGE,
            parts={KEY: {"digest": part.digest, "content": evidence}},
        )
        is True
    )
    assert inline["evidence"] == [{"score": 0.3}]
    assert row["evidence"] == [{"round_number": 1, "score": 0.7}]
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_store_removes_only_obsolete_parts_on_the_requested_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the old evidence part is passed for deletion to the part writer."""
    rows = SimpleNamespace(
        tuples=Mock(
            return_value=SimpleNamespace(
                all=Mock(return_value=[("old", "a"), (KEY, "b")])
            )
        )
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=rows))
    writer = AsyncMock()
    monkeypatch.setattr(subject, "_write_parts", writer)
    part = subject.Part(KEY, [{"score": 0.7}])

    await subject.store_evidence(session, BOARD, [part])

    statement = session.execute.await_args.args[0]
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert str(BOARD) in sql and "pageEvidence" in sql
    writer.assert_awaited_once_with(
        session, BOARD, {"old": "a", KEY: "b"}, [part], {"old"}
    )
