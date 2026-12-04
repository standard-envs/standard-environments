"""Sharing lookups only inspect reports whose read gate can use their result."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    AnalysisSource,
    AnalysisTrial,
    CompletedRound,
    JobSubmission,
    RunGroup,
)
from ge_api.services.analyses import analysis_facts
from ge_api.services.benchmark_access import shared_group, shared_job
from ge_api.services.run_group_visibility import (
    group_trial_evidence_readable_to,
    shared_analysis,
)
from ge_core.ports.identity import Principal, Role


def _analysis(target_kind: str) -> Analysis:
    """Build the fields analysis_facts reads from a stored report."""
    return Analysis(
        analysis_id=uuid4(),
        target_kind=target_kind,
        group_id=uuid4() if target_kind == "run_group" else None,
        round_id=uuid4() if target_kind == "round" else None,
        round_revision=1 if target_kind == "round" else None,
        owner_only=False,
        submitted_by="another-user",
        public_inputs=True,
        skill_overlay_id=None,
        status=AnalysisStatus.READY,
    )


def _sql(statement: sa.Select) -> str:
    """Compile the complete predicate and candidate values for comparison."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _group_sharing(principal: Principal) -> sa.ColumnElement[bool]:
    """Build the existing group grant without any named-job arm."""
    return (
        sa.select(1)
        .where(
            RunGroup.group_id == Analysis.group_id,
            shared_group(principal),
            group_trial_evidence_readable_to(principal),
        )
        .correlate_except(RunGroup)
        .exists()
    )


def _session(
    *,
    shared: set[UUID] | None = None,
    groups: list[SimpleNamespace] | None = None,
    jobs: list[tuple[UUID, UUID]] | None = None,
    trials: list[tuple[UUID, UUID]] | None = None,
) -> tuple[AsyncMock, list[sa.Select]]:
    """Mock batched facts with explicit sharing grants and target evidence."""
    sharing_queries = []

    async def scalars(statement):
        """Dispatch scalar reads by their selected mapped entity."""
        entity = statement.column_descriptions[0]["entity"]
        if entity is Analysis:
            sharing_queries.append(statement)
            return shared or set()
        if entity is RunGroup:
            return groups or []
        return []

    async def execute(statement):
        """Return named jobs and trials, foreign owners and current round revisions."""
        entity = statement.column_descriptions[0]["entity"]
        found: list[tuple] = []
        if entity is AnalysisJob:
            found = jobs or []
        elif entity is AnalysisTrial:
            found = trials or []
        elif entity is JobSubmission:
            found = [(job_id, "another-user") for _, job_id in jobs or []]
        elif entity is CompletedRound:
            round_ids = statement.compile().params["round_id_1"]
            found = [(round_id, 2) for round_id in round_ids]
        result = MagicMock()
        result.all.return_value = found
        result.__iter__.return_value = iter(found)
        return result

    return (
        AsyncMock(
            scalars=AsyncMock(side_effect=scalars),
            execute=AsyncMock(side_effect=execute),
        ),
        sharing_queries,
    )


@pytest.mark.parametrize(
    ("role", "target", "readable"),
    [
        (Role.ADMIN, "jobs", True),
        (Role.ADMIN, "event", True),
        (Role.ADMIN, "round", True),
        (Role.CONTRIBUTOR, "round", True),
        (Role.ADMIN, "refinement", False),
        (Role.CONTRIBUTOR, "refinement", False),
        (Role.ADMIN, "comparison", False),
        (Role.CONTRIBUTOR, "comparison", False),
    ],
)
async def test_read_paths_that_ignore_sharing_skip_its_query(role, target, readable):
    """Admin fallback and dedicated target gates need no sharing SQL."""
    principal = Principal(user_id="viewer", role=role)
    row = _analysis(target)
    session, sharing_queries = _session()

    facts = await analysis_facts(session, [row], principal)

    assert facts.readable == frozenset({row.analysis_id} if readable else set())
    assert facts.stale == frozenset({row.analysis_id} if target == "round" else set())
    assert not sharing_queries
    assert any(
        call.args[0].column_descriptions[0]["entity"] is AnalysisJob
        for call in session.execute.await_args_list
    )
    if target == "comparison":
        assert any(
            call.args[0].column_descriptions[0]["entity"] is AnalysisSource
            for call in session.execute.await_args_list
        )


async def test_contributor_queries_only_targets_whose_read_gate_uses_sharing():
    """Mixed batches retain the canonical sharing rule for jobs and legacy groups."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    jobs, group, denied, round_report, refinement = [
        _analysis(target)
        for target in ("jobs", "run_group", "run_group", "round", "refinement")
    ]
    rows = [jobs, group, denied, round_report, refinement]
    job_pairs = [(row.analysis_id, uuid4()) for row in (jobs, group, denied)]
    trial_id = uuid4()
    session, sharing_queries = _session(
        shared={jobs.analysis_id, group.analysis_id},
        jobs=job_pairs,
        trials=[(jobs.analysis_id, trial_id)],
    )

    facts = await analysis_facts(session, rows, principal)

    assert facts.readable == frozenset(
        {jobs.analysis_id, group.analysis_id, round_report.analysis_id}
    )
    assert facts.stale == frozenset({round_report.analysis_id})
    assert facts.job_ids == {analysis_id: [job_id] for analysis_id, job_id in job_pairs}
    assert facts.trial_ids == {jobs.analysis_id: [trial_id]}
    assert facts.source_ids == {}
    assert facts.current_revisions == {round_report.round_id: 2}
    assert facts.cancellable == frozenset()
    assert facts.deletable == frozenset()
    assert len(sharing_queries) == 1
    expected = sa.select(Analysis.analysis_id).where(
        Analysis.analysis_id.in_(
            [jobs.analysis_id, group.analysis_id, denied.analysis_id]
        ),
        shared_analysis(principal),
    )
    assert _sql(sharing_queries[0]) == _sql(expected)


@pytest.mark.parametrize("missing_group", [False, True])
async def test_admin_legacy_group_sharing_still_grants_only_shared_reports(
    missing_group,
):
    """An admin still needs named-job sharing for missing or owner-only groups."""
    principal = Principal(user_id="viewer", role=Role.ADMIN)
    shared, denied = _analysis("run_group"), _analysis("run_group")
    groups = [
        SimpleNamespace(
            group_id=row.group_id, submitted_by="another-user", owner_only=True
        )
        for row in (shared, denied)
    ]
    session, sharing_queries = _session(
        shared={shared.analysis_id},
        groups=[] if missing_group else groups,
        jobs=[(row.analysis_id, uuid4()) for row in (shared, denied)],
    )

    facts = await analysis_facts(session, [shared, denied], principal)

    assert facts.readable == frozenset({shared.analysis_id})
    assert len(sharing_queries) == 1
    assert _sql(sharing_queries[0]) == _sql(
        sa.select(Analysis.analysis_id).where(
            Analysis.analysis_id.in_([shared.analysis_id, denied.analysis_id]),
            shared_analysis(principal),
        )
    )


@pytest.mark.parametrize("named_round", [False, True])
async def test_group_sharing_omits_named_jobs_when_no_candidate_names_one(named_round):
    """Group grants survive without compiling the unused named-job predicate."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    shared, denied, round_report = [
        _analysis(target) for target in ("run_group", "run_group", "round")
    ]
    rows = [shared, denied, round_report] if named_round else [shared, denied]
    job_pairs = [(round_report.analysis_id, uuid4())] if named_round else []
    session, sharing_queries = _session(
        shared={shared.analysis_id},
        jobs=job_pairs,
        groups=[
            SimpleNamespace(
                group_id=row.group_id, submitted_by="another-user", owner_only=False
            )
            for row in (shared, denied)
        ],
    )

    facts = await analysis_facts(session, rows, principal)

    assert facts.readable == frozenset(
        {shared.analysis_id, round_report.analysis_id}
        if named_round
        else {shared.analysis_id}
    )
    assert facts.job_ids == {key: [value] for key, value in job_pairs}
    assert len(sharing_queries) == 1
    assert "analysis_jobs" not in _sql(sharing_queries[0])
    assert _sql(sharing_queries[0]) == _sql(
        sa.select(Analysis.analysis_id).where(
            Analysis.analysis_id.in_([shared.analysis_id, denied.analysis_id]),
            Analysis.owner_only.is_(False),
            _group_sharing(principal),
        )
    )


def test_default_sharing_keeps_both_canonical_grant_arms():
    """Other callers retain the existing group OR every-named-job predicate."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    named = (
        sa.select(1)
        .where(AnalysisJob.analysis_id == Analysis.analysis_id)
        .correlate_except(AnalysisJob)
        .exists()
    )
    foreign = (
        sa.select(1)
        .where(
            AnalysisJob.analysis_id == Analysis.analysis_id,
            ~shared_job(principal, AnalysisJob.job_id),
        )
        .correlate_except(AnalysisJob)
        .exists()
    )
    expected = sa.and_(
        Analysis.owner_only.is_(False),
        sa.or_(_group_sharing(principal), sa.and_(named, ~foreign)),
    )

    assert _sql(
        sa.select(Analysis.analysis_id).where(shared_analysis(principal))
    ) == _sql(sa.select(Analysis.analysis_id).where(expected))
