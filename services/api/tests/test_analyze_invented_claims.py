"""A board's invented-claim rate: each scored run's newest explicit assessment from a
report the viewer may read, counted once, with unknown runs and an unavailable rate."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import AnalysisTarget
from ge_api.services import analyze_invented_claims as claims
from ge_api.services.analyze_invented_claims import summarize
from ge_core.ports.identity import Principal, Role

R1, R2, R3, R4, R9 = (UUID(int=n) for n in (1, 2, 3, 4, 9))
OLD, NEW = UUID(int=100), UUID(int=200)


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
    """A session whose report read returns *reports* and newest read *rows*."""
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
    reports = [
        SimpleNamespace(
            analysis_id=OLD, target_kind=AnalysisTarget.JOBS, submitted_by="x"
        ),
        SimpleNamespace(analysis_id=NEW, target_kind=kind, submitted_by="launcher"),
    ]
    session = _session([(R1, True)], reports)
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={R1: {"a"}}))
    facts = AsyncMock(return_value=SimpleNamespace(readable=frozenset({OLD, NEW})))
    monkeypatch.setattr(claims, "analysis_facts", facts)

    result = await claims.board_invented_claims(
        session, _viewer(role), UUID(int=7), [R1]
    )

    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert ([OLD, NEW] if expected else [OLD]) in compiled.params.values()
    assert result["total"] == {"invented": 1, "assessed": 1, "unknown": 0, "rate": 1.0}


async def test_an_unreadable_report_is_not_counted(monkeypatch) -> None:
    """The analysis readers' rule decides: a report it refuses supplies no label."""
    reports = [
        SimpleNamespace(
            analysis_id=NEW, target_kind=AnalysisTarget.JOBS, submitted_by="x"
        )
    ]
    session = _session([(R1, True)], reports)
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={R1: {"a"}}))
    facts = AsyncMock(return_value=SimpleNamespace(readable=frozenset()))
    monkeypatch.setattr(claims, "analysis_facts", facts)

    result = await claims.board_invented_claims(session, _viewer(), UUID(int=7), [R1])

    session.execute.assert_not_awaited()
    assert result["total"] == {"invented": 0, "assessed": 0, "unknown": 1, "rate": None}


async def test_a_board_without_scored_runs_reads_no_reports(monkeypatch) -> None:
    """No scored run in scope: nothing is read, and the rate is unavailable."""
    session = _session([], [])
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={}))

    result = await claims.board_invented_claims(session, _viewer(), UUID(int=7), [])

    session.execute.assert_not_awaited()
    session.scalars.assert_not_awaited()
    assert result == {
        "configs": [],
        "total": {"invented": 0, "assessed": 0, "unknown": 0, "rate": None},
    }


class _Asked(Exception):
    """Ends a read once the readers' rule has been asked."""


async def test_the_readers_rule_never_sees_a_report_whose_metrics_are_refused(
    monkeypatch,
) -> None:
    """Another launcher's round report is dropped before `analysis_facts` runs, so a
    flood of them adds nothing to that rule's work."""
    reports = [
        SimpleNamespace(
            analysis_id=OLD, target_kind=AnalysisTarget.JOBS, submitted_by="x"
        ),
        SimpleNamespace(
            analysis_id=NEW, target_kind=AnalysisTarget.ROUND, submitted_by="launcher"
        ),
    ]
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={R1: {"a"}}))
    facts = AsyncMock(side_effect=_Asked)
    monkeypatch.setattr(claims, "analysis_facts", facts)

    with pytest.raises(_Asked):
        await claims.board_invented_claims(
            _session([], reports), _viewer(), UUID(int=7), [R1]
        )

    assert facts.await_args is not None
    assert [report.analysis_id for report in facts.await_args.args[1]] == [OLD]


async def test_each_run_s_newest_assessment_is_picked_in_sql(monkeypatch) -> None:
    """One row per run reaches Python: the newest eligible report's, then the higher
    id's, then the earlier line's, with a null assessment kept as the newest."""
    reports = [
        SimpleNamespace(
            analysis_id=OLD, target_kind=AnalysisTarget.JOBS, submitted_by="x"
        )
    ]
    session = _session([], reports)
    monkeypatch.setattr(claims, "run_configs", AsyncMock(return_value={R1: {"a"}}))
    readable = SimpleNamespace(readable=frozenset({OLD}))
    monkeypatch.setattr(claims, "analysis_facts", AsyncMock(return_value=readable))

    await claims.board_invented_claims(session, _viewer(), UUID(int=7), [R1])

    compiled = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).split())
    assert "SELECT DISTINCT ON (trial_outcomes_1.root_trial_id)" in sql
    assert (
        "ORDER BY trial_outcomes_1.root_trial_id, coalesce(analyses.ended_at,"
        " analyses.created_at) DESC, analyses.analysis_id DESC,"
        " analysis_attempts.position" in sql
    )
    assert "analysis_attempts.invented_claim_schema IN" in sql
    assert "invented_claim IS NOT NULL" not in sql
    assert [OLD] in compiled.params.values()
