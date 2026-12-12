"""A report's findings projection tells its benchmark's Analyze panel once, when it
writes the rows, since a verdict can leave every watched issue column as it was."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from ge_api.services import analysis_findings as findings

SPEC = SimpleNamespace(attempts="a.csv", misses="m.json", suggestions="s.json")


@pytest.mark.parametrize(
    ("claimed", "scoped", "told"),
    [(True, True, True), (False, True, False), (True, False, True)],
    ids=["projected", "a-retry", "spans-benchmarks"],
)
async def test_a_projection_notifies_its_benchmark_when_it_writes_issue_rows(
    monkeypatch, claimed, scoped, told
) -> None:
    """The projection that claims a report sends the notice, one spanning benchmarks
    too, as a board's invented-claim rate reads its attempts; a retry sends none."""
    analysis_id = uuid4()
    report = SimpleNamespace(
        producer="run-analysis@0.12.0",
        round_id=None,
        group_id=uuid4(),
        previous_analysis_id=None,
        ended_at=datetime(2026, 10, 27, tzinfo=UTC),
        created_at=datetime(2026, 10, 27, tzinfo=UTC),
    )
    session = MagicMock()
    # The report row, then the id the findings mark returns to whoever set it.
    session.scalar = AsyncMock(side_effect=[report, analysis_id if claimed else None])
    session.scalars = AsyncMock(return_value=[])
    sessions = MagicMock()
    sessions.return_value.__aenter__.return_value = session
    notice = AsyncMock()
    monkeypatch.setattr(findings, "_declared", lambda _producer: SPEC)
    monkeypatch.setattr(findings, "index_analysis_files", AsyncMock())
    scope = SimpleNamespace() if scoped else None
    monkeypatch.setattr(findings, "scope_of", AsyncMock(return_value=scope))
    for write in ("_insert_misses", "_raise_issues", "_record_verdicts"):
        monkeypatch.setattr(findings, write, AsyncMock())
    monkeypatch.setattr(findings, "notify_benchmark_analyses", notice)

    await findings.project_findings(sessions, MagicMock(), analysis_id)

    if told:
        notice.assert_awaited_once_with(session, analysis_ids=[analysis_id])
    else:
        notice.assert_not_awaited()
