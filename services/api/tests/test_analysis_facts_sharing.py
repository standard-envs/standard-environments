"""Sharing lookups only inspect reports whose read gate can use their result."""

import re
import warnings
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.compiler import COLLECT_CARTESIAN_PRODUCTS, WARN_LINTING, Linting

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    AnalysisSource,
    AnalysisTrial,
    CompletedRound,
    JobSubmission,
    RunGroup,
    Trial,
)
from ge_api.services.analyses import analysis_facts
from ge_api.services.benchmark_access import shared_group, shared_job
from ge_api.services.run_group_summaries import (
    list_run_groups,
    read_stored_run_group,
)
from ge_api.services.run_group_visibility import (
    _contributing_trials,
    _hidden_group_arms,
    _hidden_job_group_ids,
    _hidden_shared_group_ids,
    _trialless_jobs,
    group_trial_data_readable_to,
    group_trial_evidence_readable_to,
    shared_analysis,
    trial_data_visible_to_group_list,
)
from ge_api.services.run_groups import RunGroupNotFound
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.visibility import trial_readable_to, trial_visible_to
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


def _sql(statement: sa.ClauseElement) -> str:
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
            ~shared_job(
                principal,
                AnalysisJob.job_id,
                candidate_job_ids=sa.select(AnalysisJob.job_id).correlate(None),
            ),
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


_PROBE_RE = re.compile(
    r"SELECT (?P<alias>[a-zA-Z_][a-zA-Z0-9_]*)\.group_id "
    r"FROM \(.*?\) AS (?P=alias) "
    r"WHERE EXISTS \(SELECT 1 FROM (?P<inner_from>.+?) "
    r"WHERE (?P<inner_where>.+?) LIMIT ALL OFFSET 0\)",
)
_JOB_PROBE_RE = re.compile(
    r"SELECT (?P<alias>[a-zA-Z_][a-zA-Z0-9_]*)\.group_id "
    r"FROM \(.*?\) AS (?P=alias) "
    r"WHERE EXISTS \(SELECT 1 FROM (?P<inner_from>job_submissions) "
    r"WHERE (?P<inner_where>.+?) LIMIT ALL OFFSET 0\)",
)


def _extract_job_probe(sql: str) -> tuple[str, str, str]:
    """Return `(jobs_alias, inner_from, inner_where)` for a valid job probe."""
    flat = " ".join(sql.split())
    match = _JOB_PROBE_RE.search(flat)
    assert match is not None, "missing correlated job EXISTS (... LIMIT ALL OFFSET 0)"
    alias = match.group("alias")
    inner_from = match.group("inner_from").strip()
    inner_where = match.group("inner_where").strip()
    assert inner_from == "job_submissions"
    assert f"job_submissions.job_id = {alias}.job_id" in inner_where
    assert inner_where.endswith("IS NOT true")
    assert f"AS {alias} JOIN LATERAL" not in flat
    return alias, inner_from, inner_where


def _compile_linted(statement: sa.ClauseElement) -> tuple[str, list[str]]:
    """Compile *statement* for Postgres with literal binds and cartesian linting."""
    dialect = postgresql.dialect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        compiled = dialect.statement_compiler(
            dialect,
            statement,
            linting=Linting(COLLECT_CARTESIAN_PRODUCTS | WARN_LINTING),
            compile_kwargs={"literal_binds": True},
        )
        sql = " ".join(str(compiled).split())
        if compiled.from_linter is not None:
            compiled.from_linter.warn()
    return sql, [f"{item.category.__name__}: {item.message}" for item in caught]


def _extract_evidence_probe(sql: str) -> tuple[str, str, str]:
    """Return `(contrib_alias, inner_from, inner_where)` for a valid trial probe."""
    flat = " ".join(sql.split())
    match = _PROBE_RE.search(flat)
    assert match is not None, "missing correlated EXISTS (... LIMIT ALL OFFSET 0) probe"
    alias = match.group("alias")
    inner_from = match.group("inner_from").strip()
    inner_where = match.group("inner_where").strip()
    assert inner_from == "trials", f"probe FROM must be trials only, got {inner_from!r}"
    assert f"trials.trial_id = {alias}.trial_id" in inner_where
    assert inner_where.endswith("IS NOT true")
    return alias, inner_from, inner_where


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
@pytest.mark.parametrize("entry", ["evidence", "shared_group_only", "shared_mixed"])
def test_group_trial_evidence_probes_contributing_trials_without_warnings(
    role: Role, entry: str
) -> None:
    """Shared report evidence probes each contributing trial with `OFFSET 0` and
    zero FromLinter warnings for both contributors and non-submitter admins."""
    principal = Principal(user_id="viewer", role=role)
    if entry == "evidence":
        statement = sa.select(RunGroup.group_id).where(
            group_trial_evidence_readable_to(principal)
        )
    elif entry == "shared_group_only":
        statement = sa.select(Analysis.analysis_id).where(
            shared_analysis(principal, include_named_jobs=False)
        )
    else:
        statement = sa.select(Analysis.analysis_id).where(
            shared_analysis(principal, include_named_jobs=True)
        )

    bound_sql, lint_warnings = _compile_linted(statement)

    assert lint_warnings == []
    alias, _inner_from, inner_where = _extract_evidence_probe(bound_sql)
    _job_alias, _job_from, job_where = _extract_job_probe(bound_sql)
    assert f"AS {alias} JOIN LATERAL" not in bound_sql
    assert "run_groups.submitted_by = 'viewer'" in bound_sql
    assert "FROM job_submissions" in bound_sql
    assert "trials.owner_only IS false" in inner_where
    assert "job_submissions.harbor_job_config" in inner_where
    assert "job_submissions.harbor_job_config ->> 'owner_only'" in job_where


def test_evidence_probe_check_rejects_broken_correlation_wrong_key_and_no_offset() -> (
    None
):
    """Reintroducing a FROM table, using the wrong key, or dropping OFFSET 0 fails."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    contributing = _contributing_trials(group=RunGroup).subquery()

    reintroduced_from = sa.select(contributing.c.group_id).where(
        sa.select(1)
        .select_from(Trial)
        .where(
            Trial.trial_id == contributing.c.trial_id,
            trial_readable_to(principal).is_not(True),
        )
        .correlate()
        .offset(0)
        .exists()
    )
    wrong_key = sa.select(contributing.c.group_id).where(
        sa.select(1)
        .select_from(Trial)
        .where(
            Trial.job_id == contributing.c.trial_id,
            trial_readable_to(principal).is_not(True),
        )
        .correlate(contributing)
        .offset(0)
        .exists()
    )
    no_offset = sa.select(contributing.c.group_id).where(
        sa.select(1)
        .select_from(Trial)
        .where(
            Trial.trial_id == contributing.c.trial_id,
            trial_readable_to(principal).is_not(True),
        )
        .correlate(contributing)
        .exists()
    )

    for broken in (reintroduced_from, wrong_key, no_offset):
        with pytest.raises(AssertionError):
            _extract_evidence_probe(_sql(broken))


def test_job_probe_check_rejects_broken_correlation_wrong_key_and_no_offset() -> None:
    """Reintroducing a FROM table, using the wrong key, or dropping OFFSET 0 fails."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    jobs = _trialless_jobs(group=RunGroup)

    reintroduced_from = sa.select(jobs.c.group_id).where(
        sa.select(1)
        .select_from(JobSubmission)
        .where(
            JobSubmission.job_id == jobs.c.job_id,
            job_visible_to(principal).is_not(True),
        )
        .correlate()
        .offset(0)
        .exists()
    )
    wrong_key = sa.select(jobs.c.group_id).where(
        sa.select(1)
        .select_from(JobSubmission)
        .where(
            JobSubmission.task_id == jobs.c.job_id,
            job_visible_to(principal).is_not(True),
        )
        .correlate(jobs)
        .offset(0)
        .exists()
    )
    no_offset = sa.select(jobs.c.group_id).where(
        sa.select(1)
        .select_from(JobSubmission)
        .where(
            JobSubmission.job_id == jobs.c.job_id,
            job_visible_to(principal).is_not(True),
        )
        .correlate(jobs)
        .exists()
    )

    for broken in (reintroduced_from, wrong_key, no_offset):
        with pytest.raises(AssertionError):
            _extract_job_probe(_sql(broken))


def test_group_trial_evidence_preserves_aliased_group_correlation_and_3vl() -> None:
    """An aliased RunGroup correlates cleanly with zero warnings and keeps 3VL."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    outer = sa.orm.aliased(RunGroup, name="rg_outer")
    statement = sa.select(outer.group_id).where(
        group_trial_evidence_readable_to(principal, group=outer)
    )

    bound_sql, lint_warnings = _compile_linted(statement)

    assert lint_warnings == []
    _extract_evidence_probe(bound_sql)
    _extract_job_probe(bound_sql)
    assert "rg_outer.submitted_by = 'viewer' OR NOT (EXISTS (" in bound_sql
    assert "run_group_attempt_executions.group_id = rg_outer.group_id" in bound_sql


def test_group_trial_evidence_adds_no_purge_filter_beyond_contributing_regrades() -> (
    None
):
    """Report evidence keeps only the contributing-regrade purge clause, unlike
    group trial-data reads which also filter purged source trials and jobs."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    contributing_sql = _sql(_contributing_trials(group=RunGroup))
    evidence_sql = _sql(
        sa.select(RunGroup.group_id).where(group_trial_evidence_readable_to(principal))
    )
    data_sql = _sql(
        sa.select(RunGroup.group_id).where(group_trial_data_readable_to(principal))
    )

    assert evidence_sql.count("purged_at") == contributing_sql.count("purged_at")
    assert data_sql.count("purged_at") > evidence_sql.count("purged_at")


async def test_untargeted_group_visibility_consumers_keep_join_arm_without_offset() -> (
    None
):
    """Trial-data reads and shared-row batch checks remain on the unprobed join arm."""
    contrib = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="operator", role=Role.ADMIN)
    group = RunGroup(
        group_id=uuid4(),
        owner_only=False,
        submitted_by="other",
        custom_benchmark_id=uuid4(),
    )

    for principal in (contrib, admin):
        data_sql = " ".join(
            _sql(
                sa.select(RunGroup.group_id).where(
                    group_trial_data_readable_to(principal)
                )
            ).split()
        )
        assert _PROBE_RE.search(data_sql) is None
        assert _JOB_PROBE_RE.search(data_sql) is None
        assert "JOIN trials ON trials.trial_id =" in data_sql
        assert "JOIN job_submissions ON job_submissions.job_id =" in data_sql

    arms_trials, arms_jobs = _hidden_group_arms(
        _contributing_trials(group=RunGroup).subquery(),
        _trialless_jobs(group=RunGroup),
        trial_visible_to(contrib),
        job_visible_to(contrib),
    )
    arms_sql = " ".join(_sql(sa.union(arms_trials, arms_jobs)).split())
    assert _PROBE_RE.search(arms_sql) is None
    assert _JOB_PROBE_RE.search(arms_sql) is None
    assert "JOIN trials ON trials.trial_id =" in arms_sql
    assert "JOIN job_submissions ON job_submissions.job_id =" in arms_sql

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=False),
        scalars=AsyncMock(return_value=[]),
    )
    asked = cast(Any, session)
    assert await trial_data_visible_to_group_list(asked, group, principal=contrib)
    assert await _hidden_shared_group_ids(asked, (group,)) == set()
    assert await _hidden_job_group_ids(asked, [group.group_id], contrib) == set()
    for captured, has_trials in (
        (session.scalar.await_args.args[0], True),
        (session.scalars.await_args_list[0].args[0], True),
        (session.scalars.await_args_list[1].args[0], False),
    ):
        captured_sql = " ".join(_sql(captured).split())
        assert _PROBE_RE.search(captured_sql) is None
        assert _JOB_PROBE_RE.search(captured_sql) is None
        if has_trials:
            assert "JOIN trials ON trials.trial_id =" in captured_sql
        assert "JOIN job_submissions ON job_submissions.job_id =" in captured_sql


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
@pytest.mark.parametrize("read", ["list", "detail"])
async def test_stored_group_reads_probe_each_contributing_trial(
    role: Role, read: str
) -> None:
    """`GET /run-groups` and `GET /run-groups/{id}` ask the per-viewer trial-data check
    through the `OFFSET 0` probe, so Postgres reads each contributing trial by key."""
    principal = Principal(user_id="viewer", role=role)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[]))),
        scalar=AsyncMock(return_value=0),
    )

    if read == "list":
        assert await list_run_groups(
            cast(Any, session),
            principal,
            dataset_id=None,
            custom_benchmark_id=uuid4(),
            limit=50,
            offset=100,
        ) == ([], 0)
    else:
        with pytest.raises(RunGroupNotFound):
            await read_stored_run_group(cast(Any, session), uuid4(), principal)

    bound_sql, lint_warnings = _compile_linted(session.execute.await_args.args[0])
    assert lint_warnings == []
    _alias, _inner_from, inner_where = _extract_evidence_probe(bound_sql)
    _job_alias, _job_from, job_where = _extract_job_probe(bound_sql)
    assert "run_groups.submitted_by = 'viewer' OR NOT (EXISTS (" in bound_sql
    assert "trials.owner_only IS false" in inner_where
    if role is Role.CONTRIBUTOR:
        # The trial-data rule's purge check, which the report evidence wrapper drops.
        assert "job_submissions.purged_at IS NOT NULL" in inner_where
        assert "job_submissions.purged_at IS NULL" in job_where


def test_probed_trial_data_check_keeps_the_purge_filters() -> None:
    """The probe changes only how trials are read: the probed trial-data check keeps
    every purge clause of the default one, which report evidence leaves out."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)

    def count(check: sa.ColumnElement[bool]) -> int:
        """Purge clauses in a group check's compiled SQL."""
        return _sql(sa.select(RunGroup.group_id).where(check)).count("purged_at")

    probed = count(group_trial_data_readable_to(principal, probe_each_trial=True))
    assert probed == count(group_trial_data_readable_to(principal))
    assert probed > count(group_trial_evidence_readable_to(principal))


async def test_named_report_loses_and_regains_its_share():
    """Sharing is checked again on the next read of the same named report."""
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    report = _analysis("jobs")
    grants = {report.analysis_id}
    session, lookups = _session(shared=grants, jobs=[(report.analysis_id, uuid4())])
    assert (await analysis_facts(session, [report], viewer)).readable == grants
    grants.clear()
    assert not (await analysis_facts(session, [report], viewer)).readable
    grants.add(report.analysis_id)
    assert (await analysis_facts(session, [report], viewer)).readable == grants
    assert len(lookups) == 3
    for lookup in lookups:
        sql = " ".join(_sql(lookup).split())
        assert ".job_id IN (SELECT analysis_jobs.job_id FROM analysis_jobs)" in sql
