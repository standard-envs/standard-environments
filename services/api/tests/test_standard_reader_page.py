"""Standard leaderboard reads for an ordinary benchmark sharee."""

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_reader_group_pages import _page

from ge_api.db.tables import AnalyzeReaderGroupStats, CustomBenchmark
from ge_api.services import analyze_stats, ordinary_reader
from ge_api.services import custom_benchmark_leaderboard as leaderboard
from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(
    ("user_id", "role", "revision", "saved_group", "fresh", "served"),
    [
        ("reader", Role.CONTRIBUTOR, None, True, True, True),
        ("owner", Role.CONTRIBUTOR, None, True, True, False),
        ("reader", Role.DEV, None, True, True, False),
        ("reader", Role.CONTRIBUTOR, "old", True, True, False),
        ("reader", Role.CONTRIBUTOR, None, False, True, False),
        ("reader", Role.CONTRIBUTOR, None, True, False, False),
    ],
    ids=["reader", "owner", "operator", "named-revision", "omitted-group", "stale"],
)
async def test_standard_rest_page_uses_the_reader_partition_when_covered(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    user_id: str,
    role: Role,
    revision: str | None,
    saved_group: bool,
    fresh: bool,
    served: bool,
) -> None:
    """The fresh sharee's page wins, with the other reads keeping their fallback."""
    expected = _page(1)
    assert expected.group_id is not None
    benchmark = CustomBenchmark(benchmark_id=expected.benchmark_id, owner_id="owner")
    reader = Principal(user_id=user_id, role=role)
    row = AnalyzeReaderGroupStats(
        benchmark_id=expected.benchmark_id,
        group_id=expected.group_id,
        partition_id="p1",
    )
    monkeypatch.setattr(
        analyze_stats, "scores_state", AsyncMock(return_value=(False, False))
    )
    monkeypatch.setattr(analyze_stats, "marks_of", AsyncMock(return_value={}))
    monkeypatch.setattr(analyze_stats, "store_evidence", AsyncMock())
    await analyze_stats._keep_page(
        Mock(),
        row,
        expected,
        (expected.benchmark_id, expected.group_id, "p1"),
        [item.trial_id for item in expected.items[0].evidence],
        [],
        [],
        [],
        audience=ORDINARY_AUDIENCE,
    )
    stored = SimpleNamespace(
        page=row.page,
        page_id=row.page_id,
        board_id=row.board_id,
        computed_at=datetime(2026, 12, 30, 10, tzinfo=UTC),
        evidence_parts=row.evidence_parts,
        owner_computed_at=datetime(2026, 12, 30, 9, tzinfo=UTC),
    )
    session = Mock(
        scalar=AsyncMock(return_value=row.task_ids),
        execute=AsyncMock(
            return_value=Mock(one_or_none=Mock(return_value=stored if fresh else None))
        ),
    )
    monkeypatch.setattr(
        ordinary_reader, "scores_state", AsyncMock(return_value=(True, False))
    )
    monkeypatch.setattr(
        leaderboard,
        "stored_leaderboard_page",
        AsyncMock(return_value=_page(2) if user_id == benchmark.owner_id else None),
    )
    monkeypatch.setattr(
        leaderboard, "benchmark_leaderboard", AsyncMock(return_value=_page(2))
    )
    with caplog.at_level(logging.INFO):
        actual = await leaderboard.read_leaderboard(
            session,
            benchmark,
            reader,
            revision=revision,
            group_id=expected.group_id if saved_group else None,
            limit=50,
            offset=0,
        )

    assert actual.partition_id == ("p1" if served else "p2")
    assert ("answer=readers" in caplog.text) is served
    if served:
        assert actual.items[0].evidence == expected.items[0].evidence
        assert actual.computed_at == stored.computed_at
        assert actual.board_computed_at == stored.owner_computed_at
        assert actual.scores_updating and not actual.scores_stale
