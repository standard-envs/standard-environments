"""Evidence parts preserve page identity, completeness and scores."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.schemas import (
    BenchmarkLeaderboardEvidence,
    BenchmarkLeaderboardRow,
    DatasetLeaderboardConfigurationRead,
)
from ge_api.services import leaderboard_evidence_parts as subject

PAGE = UUID("00000000-0000-0000-0000-000000000010")
BOARD = UUID("00000000-0000-0000-0000-000000000020")
CONFIG = "sha256:" + "c" * 64
KEY = f'["pageEvidence", "{PAGE}", "{CONFIG}"]'
OLD_KEY = f'["pageEvidence", "{BOARD}", "{CONFIG}"]'
EVIDENCE_DIGEST = "55f4212b78fd3b0a1dba7a0ab11db2b40206d4438d54f41e7b4228fb904710e5"


def _evidence(round_number: int, score: float) -> dict[str, object]:
    """One serialized grade, as stored by a leaderboard page."""
    return BenchmarkLeaderboardEvidence(
        task_id=PAGE,
        task_name="task",
        trial_id=BOARD,
        job_id=PAGE,
        group_id=BOARD,
        round_number=round_number,
        task_digest="sha256:" + "a" * 64,
        configuration_id=CONFIG,
        score=score,
        included=True,
    ).model_dump(mode="json")


def _row(evidence: list[dict[str, object]]) -> dict[str, object]:
    """A serialized leaderboard row with one completed round."""
    configuration = DatasetLeaderboardConfigurationRead(
        digest=CONFIG,
        model_provider="provider",
        model_name="model",
        harness="harbor",
        harness_version="1",
        reasoning_effort="high",
        judges=[],
    )
    return BenchmarkLeaderboardRow(
        configuration_id=CONFIG,
        configuration=configuration,
        mean_score=0.9,
        completed_rounds=1,
        task_count=2,
        covered_tasks=2,
        next_round_covered_tasks=2,
        pass_at_k={"1": 0.9},
        evidence=[BenchmarkLeaderboardEvidence(**e) for e in evidence],
    ).model_dump(mode="json")


def test_split_moves_evidence_and_averages_only_the_next_round() -> None:
    """The saved part identifies its page and the displayed next round."""
    evidence = [
        _evidence(1, 0.9),
        _evidence(2, 0.2),
        _evidence(2, 0.8),
        _evidence(3, 0.1),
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
        == "884fa37964c728ebebbdfd08de480338f543d96df0f41d1f46685b263648fff8"
    )


def test_split_rejects_two_different_payloads_with_the_same_identity() -> None:
    """A duplicate part cannot silently replace another row's evidence."""
    first = _row([_evidence(1, 0.1)])
    second = _row([_evidence(1, 0.9)])
    with pytest.raises(ValueError, match="conflicting evidence"):
        subject.split_evidence({"items": [first], "incomplete": [second]}, PAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["missing-page", "wrong-key", "missing", "digest", "type", "count"]
)
async def test_restore_refuses_incomplete_or_mismatched_parts(damage: str) -> None:
    """A broken part never publishes a partial evidence list."""
    evidence = [_evidence(1, 0.5)]
    row = _row(evidence)
    row.pop("evidence")
    row.update(evidence_part=KEY, evidence_count=1, evidence_digest=EVIDENCE_DIGEST)
    page = {"items": [row], "incomplete": []}
    before = deepcopy(page)
    parts = {KEY: {"digest": EVIDENCE_DIGEST, "content": evidence}}
    page_id = PAGE
    if damage == "missing-page":
        page_id = None
    elif damage == "wrong-key":
        row["evidence_part"] = f'["pageEvidence", "another-page", "{CONFIG}"]'
        before = deepcopy(page)
    elif damage == "missing":
        parts = {}
    elif damage == "digest":
        parts[KEY]["digest"] = "b" * 64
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
    evidence = [_evidence(1, 0.7)]
    row = _row(evidence)
    part = subject.split_evidence({"items": [row], "incomplete": []}, PAGE)[0]
    inline = _row([_evidence(1, 0.3)])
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
    assert inline["evidence"] == [_evidence(1, 0.3)]
    assert row["evidence"] == [_evidence(1, 0.7)]
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [{}, {"items": [_row([_evidence(1, 0.3)])], "incomplete": []}],
    ids=["empty", "inline"],
)
async def test_restore_has_nothing_to_restore_when_no_row_names_a_part(
    page: dict[str, object],
) -> None:
    """A page whose rows carry their own evidence restores with no page id or read."""
    before = deepcopy(page)
    session = SimpleNamespace(execute=AsyncMock())

    assert await subject.restore_evidence(session, BOARD, page, None) is True
    assert page == before
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_store_removes_only_obsolete_parts_on_the_requested_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the old evidence part is passed for deletion to the part writer."""
    rows = SimpleNamespace(
        tuples=Mock(
            return_value=SimpleNamespace(
                all=Mock(return_value=[(OLD_KEY, "a" * 64), (KEY, "b" * 64)])
            )
        )
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=rows))
    writer = AsyncMock()
    monkeypatch.setattr(subject, "_write_parts", writer)
    part = subject.Part(KEY, [_evidence(1, 0.7)])

    await subject.store_evidence(session, BOARD, [part])

    statement = session.execute.await_args.args[0]
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert str(BOARD) in sql and "pageEvidence" in sql
    writer.assert_awaited_once_with(
        session, BOARD, {OLD_KEY: "a" * 64, KEY: "b" * 64}, [part], {OLD_KEY}
    )
