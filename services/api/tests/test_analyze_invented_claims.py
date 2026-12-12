"""A board's invented-claim rate: each scored run's newest explicit assessment from a
report the viewer may read, counted once, with unknown runs and an unavailable rate."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from ge_api.analysis_targets import AnalysisTarget
from ge_api.services import analyze_invented_claims as claims
from ge_api.services.analyze_invented_claims import Assessment, newest, summarize
from ge_core.ports.identity import Principal, Role

R1, R2, R3, R4, R9 = (UUID(int=n) for n in (1, 2, 3, 4, 9))
OLD, NEW = UUID(int=100), UUID(int=200)
EARLY, LATE = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 5, tzinfo=UTC)


def seen(
    run: UUID,
    report: UUID,
    invented: bool | None,
    *,
    at: datetime = EARLY,
    position: int = 0,
    schema: int = 1,
) -> Assessment:
    """One projected assessment of *run* in *report*."""
    return Assessment(run, report, at, position, schema, invented)


def test_the_newest_readable_report_supplies_the_label() -> None:
    """A newer report's assessment replaces an older one's for the same run."""
    found = [seen(R1, OLD, False), seen(R1, NEW, True, at=LATE)]
    assert newest(found, {OLD, NEW}) == {R1: True}
    assert newest(list(reversed(found)), {OLD, NEW}) == {R1: True}


def test_the_higher_report_id_breaks_an_equal_publication_time() -> None:
    """Two reports filed at one instant are ordered by id, whichever comes first."""
    found = [seen(R1, NEW, False), seen(R1, OLD, True)]
    assert newest(found, {OLD, NEW}) == {R1: False}
    assert newest(list(reversed(found)), {OLD, NEW}) == {R1: False}


def test_a_report_the_viewer_may_not_read_is_skipped() -> None:
    """The newest report is unreadable, so the older readable one's label stands."""
    found = [seen(R1, OLD, False), seen(R1, NEW, True, at=LATE)]
    assert newest(found, {OLD}) == {R1: False}
    assert newest(found, set()) == {}


def test_an_unknown_schema_supplies_nothing() -> None:
    """Only the schema versions this read understands count."""
    found = [seen(R1, OLD, False), seen(R1, NEW, True, at=LATE, schema=2)]
    assert newest(found, {OLD, NEW}) == {R1: False}


def test_a_newest_null_leaves_the_run_without_a_label() -> None:
    """An explicit null from the newest report replaces an older verdict: no label."""
    found = [seen(R1, OLD, True), seen(R1, NEW, None, at=LATE)]
    labels = newest(found, {OLD, NEW})
    assert labels == {R1: None}
    assert summarize(labels, {R1: {"a"}})["total"] == {
        "invented": 0,
        "assessed": 0,
        "unknown": 1,
        "rate": None,
    }


def test_two_lines_of_one_report_on_one_run_keep_the_first() -> None:
    """A report that read a run twice (its original and a regrade) gives one label."""
    found = [seen(R1, OLD, True, position=7), seen(R1, OLD, False, position=3)]
    assert newest(found, {OLD}) == {R1: False}


def test_the_rate_is_invented_over_assessed_per_run_group_and_board() -> None:
    """Each run counts once per group holding it and once on the board; a label for a
    run outside the scope counts nowhere."""
    labels = {R1: True, R2: False, R3: False, R4: None, R9: True}
    result = summarize(labels, {R1: {"a"}, R2: {"a"}, R3: {"a"}, R4: {"a", "b"}})
    assert result == {
        "configs": [
            {"config": "a", "invented": 1, "assessed": 3, "unknown": 1, "rate": 1 / 3},
            {"config": "b", "invented": 0, "assessed": 0, "unknown": 1, "rate": None},
        ],
        "total": {"invented": 1, "assessed": 3, "unknown": 1, "rate": 1 / 3},
    }


def test_runs_without_any_assessment_are_unknown() -> None:
    """A scored run no report assessed is counted as unknown, never as false."""
    result = summarize({}, {R1: {"a"}, R2: {"a"}})
    assert result["configs"] == [
        {"config": "a", "invented": 0, "assessed": 0, "unknown": 2, "rate": None}
    ]


def _viewer(role: Role = Role.CONTRIBUTOR) -> Principal:
    """A signed-in viewer of *role*."""
    return Principal(user_id="viewer", role=role)


def _session(rows: list[tuple], reports: list[SimpleNamespace]) -> MagicMock:
    """A session whose candidate read returns *rows* and report read *reports*."""
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: rows))
    session.scalars = AsyncMock(return_value=reports)
    return session


@pytest.mark.parametrize(
    ("kind", "role", "expected"),
    [
        (AnalysisTarget.RUN_GROUP, Role.CONTRIBUTOR, True),
        (AnalysisTarget.ROUND, Role.CONTRIBUTOR, False),
        (AnalysisTarget.ROUND, Role.DEV, True),
    ],
    ids=["group-report", "round-metrics-refused", "round-metrics-admin"],
)
async def test_a_board_read_applies_the_report_and_round_metric_rules(
    monkeypatch, kind, role, expected
) -> None:
    """A readable report counts unless it is another launcher's round report, whose
    metrics only its launcher and admins read."""
    newer = seen(R1, NEW, True, at=LATE)
    rows = [tuple(vars(seen(R1, OLD, False)).values()), tuple(vars(newer).values())]
    reports = [
        SimpleNamespace(
            analysis_id=OLD, target_kind=AnalysisTarget.JOBS, submitted_by="x"
        ),
        SimpleNamespace(analysis_id=NEW, target_kind=kind, submitted_by="launcher"),
    ]
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={R1: {"a"}}))
    facts = AsyncMock(return_value=SimpleNamespace(readable=frozenset({OLD, NEW})))
    monkeypatch.setattr(claims, "analysis_facts", facts)

    result = await claims.board_invented_claims(
        _session(rows, reports), _viewer(role), UUID(int=7), [R1]
    )

    assert result["total"]["invented"] == (1 if expected else 0)
    assert result["total"]["assessed"] == 1


async def test_an_unreadable_report_is_not_counted(monkeypatch) -> None:
    """The analysis readers' rule decides: a report it refuses supplies no label."""
    rows = [tuple(vars(seen(R1, NEW, True)).values())]
    reports = [
        SimpleNamespace(
            analysis_id=NEW, target_kind=AnalysisTarget.JOBS, submitted_by="x"
        )
    ]
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={R1: {"a"}}))
    facts = AsyncMock(return_value=SimpleNamespace(readable=frozenset()))
    monkeypatch.setattr(claims, "analysis_facts", facts)

    result = await claims.board_invented_claims(
        _session(rows, reports), _viewer(), UUID(int=7), [R1]
    )

    assert result["total"] == {"invented": 0, "assessed": 0, "unknown": 1, "rate": None}


async def test_a_board_without_scored_runs_reads_no_reports(monkeypatch) -> None:
    """No scored run in scope: nothing is read, and the rate is unavailable."""
    session = _session([], [])
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={}))

    result = await claims.board_invented_claims(session, _viewer(), UUID(int=7), [])

    session.execute.assert_not_awaited()
    assert result == {
        "configs": [],
        "total": {"invented": 0, "assessed": 0, "unknown": 0, "rate": None},
    }
