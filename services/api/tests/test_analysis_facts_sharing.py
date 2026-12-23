"""Sharing lookups inspect only reports whose read gate can use their result."""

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
from ge_api.db.base import uuid_array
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
from ge_api.services.benchmark_access import shared_group
from ge_api.services.run_group_summaries import (
    list_run_groups,
    read_stored_run_group,
)
from ge_api.services.run_group_visibility import (
    _contributing_trials,
    _hidden_group_arms,
    _hidden_job_group_ids,
    _hidden_shared_group_ids,
    _shared_grants_statement,
    _trialless_jobs,
    group_trial_data_readable_to,
    open_groups,
    shared_analysis_grants,
    shared_analysis_grants_query,
    trial_data_visible_to_group_list,
)
from ge_api.services.run_groups import RunGroupNotFound
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.visibility import trial_readable_to, trial_visible_to
from ge_core.ports.identity import Principal, Role


def _analysis(target_kind: str, *, group_id: UUID | None = None) -> Analysis:
    """Build the fields analysis_facts reads from a stored report."""
    return Analysis(
        analysis_id=uuid4(),
        target_kind=target_kind,
        group_id=(
            group_id
            if group_id is not None
            else (uuid4() if target_kind == "run_group" else None)
        ),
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


def _grants_query(
    principal: Principal,
    *,
    analysis_ids: list[UUID],
    group_ids: list[UUID],
    job_ids: list[UUID],
) -> sa.Select[Any] | sa.CompoundSelect[Any]:
    """Build the sharing statement anew for one viewer, its own values inside it."""
    return shared_analysis_grants_query(
        principal,
        analysis_ids=uuid_array(sorted(analysis_ids)),
        group_ids=uuid_array(sorted(group_ids)) if group_ids else None,
        job_ids=uuid_array(sorted(job_ids)) if job_ids else None,
    )


def _is_grants_query(statement: sa.Executable) -> bool:
    """Identify the unified `shared_analysis_grants` query by its tagged columns."""
    cols = getattr(statement, "selected_columns", None)
    return cols is not None and list(cols.keys()) == ["kind", "id"]


def _session(
    *,
    open_ids: set[UUID] | None = None,
    shared_groups: set[UUID] | None = None,
    shared_jobs: set[UUID] | None = None,
    groups: list[SimpleNamespace] | None = None,
    jobs: list[tuple[UUID, UUID]] | None = None,
    job_owners: dict[UUID, str] | None = None,
    private_jobs: set[UUID] | None = None,
    trials: list[tuple[UUID, UUID]] | None = None,
) -> tuple[AsyncMock, list[sa.Executable], list[str]]:
    """Mock batched facts with explicit sharing grants, owners and call order."""
    sharing_queries: list[sa.Executable] = []
    call_order: list[str] = []

    async def scalars(statement):
        """Dispatch scalar reads by their selected mapped entity."""
        entity = statement.column_descriptions[0]["entity"]
        if entity is RunGroup:
            call_order.append("run_groups")
            return groups or []
        if entity is JobSubmission:
            call_order.append("private_jobs")
            return list(private_jobs or ())
        call_order.append(f"scalars:{entity.__name__ if entity else 'other'}")
        return []

    async def execute(statement, parameters=None):
        """Return grants, named jobs/trials, owners and current round revisions."""
        found: list[tuple] = []
        if _is_grants_query(statement):
            call_order.append("shared_grants")
            sharing_queries.append(statement.params(parameters or {}))
            for aid in open_ids or ():
                found.append(("open", aid))
            for gid in shared_groups or ():
                found.append(("group", gid))
            for jid in shared_jobs or ():
                found.append(("job", jid))
        else:
            entity = statement.column_descriptions[0]["entity"]
            if entity is AnalysisJob:
                call_order.append("analysis_jobs")
                found = jobs or []
            elif entity is AnalysisTrial:
                call_order.append("analysis_trials")
                found = trials or []
            elif entity is JobSubmission:
                call_order.append("job_owners")
                owners = job_owners or {}
                found = [
                    (job_id, owners.get(job_id, "another-user"))
                    for _, job_id in jobs or []
                ]
            elif entity is CompletedRound:
                call_order.append("completed_rounds")
                round_ids = statement.compile().params["round_id_1"]
                found = [(round_id, 2) for round_id in round_ids]
            elif entity is AnalysisSource:
                call_order.append("analysis_sources")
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
        call_order,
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
    session, sharing_queries, _order = _session()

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
    """Mixed batches send only sharing candidates to the unified grants query."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    jobs, group, denied, round_report, refinement = [
        _analysis(target)
        for target in ("jobs", "run_group", "run_group", "round", "refinement")
    ]
    rows = [jobs, group, denied, round_report, refinement]
    job_pairs = [(row.analysis_id, uuid4()) for row in (jobs, group, denied)]
    trial_id = uuid4()
    session, sharing_queries, _order = _session(
        open_ids={jobs.analysis_id, group.analysis_id, denied.analysis_id},
        shared_groups={group.group_id},
        shared_jobs={job_pairs[0][1]},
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
    expected = _grants_query(
        principal,
        analysis_ids=[jobs.analysis_id, group.analysis_id, denied.analysis_id],
        group_ids=[group.group_id, denied.group_id],
        job_ids=[job_id for _, job_id in job_pairs],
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
    job_pairs = [(row.analysis_id, uuid4()) for row in (shared, denied)]
    session, sharing_queries, _order = _session(
        open_ids={shared.analysis_id, denied.analysis_id},
        shared_groups=set(),
        shared_jobs={job_pairs[0][1]},
        groups=[] if missing_group else groups,
        jobs=job_pairs,
    )

    facts = await analysis_facts(session, [shared, denied], principal)

    assert facts.readable == frozenset({shared.analysis_id})
    assert len(sharing_queries) == 1
    assert _sql(sharing_queries[0]) == _sql(
        _grants_query(
            principal,
            analysis_ids=[shared.analysis_id, denied.analysis_id],
            group_ids=[shared.group_id, denied.group_id],
            job_ids=[job_id for _, job_id in job_pairs],
        )
    )


@pytest.mark.parametrize("named_round", [False, True])
async def test_group_sharing_omits_named_jobs_when_no_candidate_names_one(named_round):
    """Group grants omit the named-job arm when no sharing candidate names a job."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    shared, denied, round_report = [
        _analysis(target) for target in ("run_group", "run_group", "round")
    ]
    rows = [shared, denied, round_report] if named_round else [shared, denied]
    job_pairs = [(round_report.analysis_id, uuid4())] if named_round else []
    session, sharing_queries, _order = _session(
        open_ids={shared.analysis_id, denied.analysis_id},
        shared_groups={shared.group_id},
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
    compiled = _sql(sharing_queries[0])
    assert "analysis_jobs" not in compiled
    assert "'job' AS kind" not in compiled
    assert compiled == _sql(
        _grants_query(
            principal,
            analysis_ids=[shared.analysis_id, denied.analysis_id],
            group_ids=[shared.group_id, denied.group_id],
            job_ids=[],
        )
    )


def test_unified_grants_query_keeps_all_canonical_grant_arms_with_one_shared_cte():
    """Mixed grants check open owner_only, distinct groups and named jobs in one SQL."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    aid, gid, jid = uuid4(), uuid4(), uuid4()
    stmt = _grants_query(principal, analysis_ids=[aid], group_ids=[gid], job_ids=[jid])
    sql, lint_warnings = _compile_linted(stmt)

    assert lint_warnings == []
    assert "analyses.owner_only IS false" in sql
    assert "'open' AS kind" in sql
    assert "'group' AS kind" in sql
    assert "'job' AS kind" in sql
    assert "analysis_group_trials AS MATERIALIZED" in sql
    assert "analysis_trialless_jobs AS MATERIALIZED" in sql
    assert "shared_report_jobs AS MATERIALIZED" in sql
    assert sql.count("AS shared_source_trial") == 1
    assert sql.count("WITH RECURSIVE") == 1
    assert "analysis_jobs" not in sql
    assert str(jid) in sql


def test_shared_analysis_grants_jobs_only_omits_group_ctes_and_probes():
    """Jobs-only batches skip group, contributing-trial and trial-less CTEs."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    aid, jid = uuid4(), uuid4()
    stmt = _grants_query(principal, analysis_ids=[aid], group_ids=[], job_ids=[jid])
    sql, lint_warnings = _compile_linted(stmt)

    assert lint_warnings == []
    assert "'open' AS kind" in sql
    assert "'job' AS kind" in sql
    assert "'group' AS kind" not in sql
    assert "analysis_group_trials" not in sql
    assert "analysis_trialless_jobs" not in sql
    assert "shared_report_jobs AS MATERIALIZED" in sql
    assert sql.count("AS shared_source_trial") == 1
    assert sql.count("WITH RECURSIVE") == 1
    assert "analysis_jobs" not in sql


def test_shared_analysis_grants_admin_group_only_skips_shared_job_cte():
    """Admin group-only checks need evidence privacy only, never _shared_job_ids."""
    principal = Principal(user_id="viewer", role=Role.ADMIN)
    aid, gid = uuid4(), uuid4()
    stmt = _grants_query(principal, analysis_ids=[aid], group_ids=[gid], job_ids=[])
    sql, lint_warnings = _compile_linted(stmt)

    assert lint_warnings == []
    assert "'group' AS kind" in sql
    assert "'job' AS kind" not in sql
    assert "shared_report_jobs" not in sql
    assert "shared_source_trial" not in sql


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
        linter = getattr(compiled, "from_linter", None)
        if linter is not None:
            linter.warn()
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
@pytest.mark.parametrize("entry", ["group_only", "mixed"])
def test_group_trial_evidence_probes_contributing_trials_without_warnings(
    role: Role, entry: str
) -> None:
    """Shared report evidence probes each contributing trial and materialized
    trial-less job with `OFFSET 0` and zero FromLinter warnings."""
    principal = Principal(user_id="viewer", role=role)
    statement = _grants_query(
        principal,
        analysis_ids=[uuid4()],
        group_ids=[uuid4()],
        job_ids=[uuid4()] if entry == "mixed" else [],
    )

    bound_sql, lint_warnings = _compile_linted(statement)

    assert lint_warnings == []
    alias, _inner_from, inner_where = _extract_evidence_probe(bound_sql)
    _job_alias, _job_from, job_where = _extract_job_probe(bound_sql)
    assert f"AS {alias} JOIN LATERAL" not in bound_sql
    assert "analysis_group_trials AS MATERIALIZED" in bound_sql
    assert "analysis_trialless_jobs AS MATERIALIZED" in bound_sql
    assert "run_groups.submitted_by = 'viewer'" in bound_sql
    assert "FROM job_submissions" in bound_sql
    assert "trials.owner_only IS false" in inner_where
    assert "job_submissions.harbor_job_config" in inner_where
    assert "job_submissions.harbor_job_config ->> 'owner_only'" in job_where
    expected_lineage = 0 if (role is Role.ADMIN and entry == "group_only") else 1
    assert bound_sql.count("AS shared_source_trial") == expected_lineage
    assert bound_sql.count("WITH RECURSIVE") == expected_lineage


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


def test_group_trial_evidence_preserves_correlation_and_3vl() -> None:
    """Grants group arm and aliased probed trial-data checks keep 0 warnings and 3VL."""
    principal = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    grants_sql, grants_warnings = _compile_linted(
        _grants_query(
            principal, analysis_ids=[uuid4()], group_ids=[uuid4()], job_ids=[]
        )
    )
    assert grants_warnings == []
    _extract_evidence_probe(grants_sql)
    _extract_job_probe(grants_sql)
    assert "run_groups.submitted_by = 'viewer' OR NOT (EXISTS (" in grants_sql
    assert "analysis_group_trials.group_id = run_groups.group_id" in grants_sql
    assert "analysis_trialless_jobs.group_id = run_groups.group_id" in grants_sql

    outer = sa.orm.aliased(RunGroup, name="rg_outer")
    statement = sa.select(outer.group_id).where(
        group_trial_data_readable_to(principal, group=outer, probe_each_trial=True)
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
    gid = uuid4()
    contributing_sql = _sql(_contributing_trials(group_ids=[gid]))
    evidence_sql = _sql(
        _grants_query(principal, analysis_ids=[uuid4()], group_ids=[gid], job_ids=[])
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
    assert await trial_data_visible_to_group_list(asked, group)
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
    """`GET /run-groups`, and `open_groups` behind `GET /run-groups/{id}`, ask the
    trial-data check through the `OFFSET 0` probe, reading each trial by key."""
    principal = Principal(user_id="viewer", role=role)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=MagicMock(all=MagicMock(return_value=[]))),
        scalar=AsyncMock(return_value=0),
        scalars=AsyncMock(return_value=[]),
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
        statement = session.execute.await_args.args[0]
    else:
        with pytest.raises(RunGroupNotFound):
            await read_stored_run_group(cast(Any, session), uuid4(), principal)
        assert await open_groups(cast(Any, session), [uuid4()], principal) == []
        kept, values = session.scalars.await_args.args
        statement = kept.params(values)

    bound_sql, lint_warnings = _compile_linted(statement)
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
    evidence_count = _sql(
        _grants_query(
            principal, analysis_ids=[uuid4()], group_ids=[uuid4()], job_ids=[]
        )
    ).count("purged_at")
    assert probed > evidence_count


async def test_named_report_loses_and_regains_its_share():
    """Sharing is checked again on the next read and anchored to report jobs only."""
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    report = _analysis("jobs")
    job_id = uuid4()
    shared_jobs = {job_id}
    session, lookups, _order = _session(
        open_ids={report.analysis_id},
        shared_jobs=shared_jobs,
        jobs=[(report.analysis_id, job_id)],
    )
    assert (await analysis_facts(session, [report], viewer)).readable == {
        report.analysis_id
    }
    shared_jobs.clear()
    assert not (await analysis_facts(session, [report], viewer)).readable
    shared_jobs.add(job_id)
    assert (await analysis_facts(session, [report], viewer)).readable == {
        report.analysis_id
    }
    assert len(lookups) == 3
    for lookup in lookups:
        sql = " ".join(_sql(lookup).split())
        assert "FROM analysis_jobs" not in sql
        assert "unnest(" in sql
        assert str(job_id) in sql


async def test_analysis_facts_deduplicates_groups_and_checks_denials_after_sharing():
    """Distinct groups are checked once; `run_groups` and `private_jobs` stay after
    sharing; immutable owned jobs skip sharing while admin groups do not."""
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    shared_group_id, other_group_id = uuid4(), uuid4()
    rg1 = _analysis("run_group", group_id=shared_group_id)
    rg2 = _analysis("run_group", group_id=shared_group_id)
    rg3 = _analysis("run_group", group_id=other_group_id)
    foreign_jobs_report = _analysis("jobs")
    owned_jobs_report = _analysis("jobs")
    foreign_j1, foreign_j2, owned_j = uuid4(), uuid4(), uuid4()

    session, lookups, order = _session(
        open_ids={
            rg1.analysis_id,
            rg2.analysis_id,
            rg3.analysis_id,
            foreign_jobs_report.analysis_id,
        },
        shared_groups={shared_group_id},
        shared_jobs={foreign_j1, foreign_j2},
        jobs=[
            (foreign_jobs_report.analysis_id, foreign_j1),
            (foreign_jobs_report.analysis_id, foreign_j2),
            (owned_jobs_report.analysis_id, owned_j),
        ],
        job_owners={owned_j: viewer.user_id},
    )

    facts = await analysis_facts(
        session, [rg1, rg2, rg3, foreign_jobs_report, owned_jobs_report], viewer
    )

    assert facts.readable == frozenset(
        {
            rg1.analysis_id,
            rg2.analysis_id,
            foreign_jobs_report.analysis_id,
            owned_jobs_report.analysis_id,
        }
    )
    assert len(lookups) == 1
    sql = _sql(lookups[0])
    # Distinct groups only: shared_group_id appears once in the group array bind.
    assert sql == _sql(
        _grants_query(
            viewer,
            analysis_ids=[
                rg1.analysis_id,
                rg2.analysis_id,
                rg3.analysis_id,
                foreign_jobs_report.analysis_id,
            ],
            group_ids=[shared_group_id, other_group_id],
            job_ids=[foreign_j1, foreign_j2],
        )
    )
    assert str(owned_j) not in sql
    # Every denial read stays strictly after the sharing read.
    assert order.index("shared_grants") < order.index("run_groups")
    assert order.index("shared_grants") < order.index("private_jobs")


async def test_analysis_facts_legacy_group_and_jobs_and_owner_only_recheck():
    """Legacy row with group + jobs passes via either arm, and fails when closed."""
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    by_group = _analysis("run_group")
    by_jobs = _analysis("run_group")
    closed_in_db = _analysis("run_group")
    j_group, j_jobs, j_closed = uuid4(), uuid4(), uuid4()
    job_pairs = [
        (by_group.analysis_id, j_group),
        (by_jobs.analysis_id, j_jobs),
        (closed_in_db.analysis_id, j_closed),
    ]
    session, _lookups, _order = _session(
        open_ids={by_group.analysis_id, by_jobs.analysis_id},
        shared_groups={by_group.group_id, closed_in_db.group_id},
        shared_jobs={j_jobs, j_closed},
        jobs=job_pairs,
    )

    facts = await analysis_facts(session, [by_group, by_jobs, closed_in_db], viewer)

    assert facts.readable == frozenset({by_group.analysis_id, by_jobs.analysis_id})


def _normalize_aliases(sql: str) -> str:
    """Collapse numbered SQLAlchemy aliases to compare standalone and embedded SQL."""
    return re.sub(r"\b([a-z][a-z0-9_]*)_\d+\b", r"\1_N", " ".join(sql.split()))


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
def test_group_arm_includes_canonical_shared_group_predicate(role: Role) -> None:
    """Group arm enforces `shared_group(principal)` for contributors and admins."""
    principal = Principal(user_id="viewer", role=role)
    stmt = _grants_query(
        principal, analysis_ids=[uuid4()], group_ids=[uuid4()], job_ids=[]
    )
    sql, lint_warnings = _compile_linted(stmt)

    assert lint_warnings == []
    group_arm = sql.split("SELECT 'group' AS kind", 1)[1]
    expected_stmt = _sql(sa.select(RunGroup.group_id).where(shared_group(principal)))
    expected = _normalize_aliases(expected_stmt.split("WHERE ", 1)[1])
    assert expected in _normalize_aliases(group_arm)


async def test_named_jobs_report_requires_every_named_job_shared() -> None:
    """A jobs report with one shared and one unshared job stays unreadable."""
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    report = _analysis("jobs")
    j_shared, j_unshared = uuid4(), uuid4()
    shared_jobs = {j_shared}
    session, _lookups, _order = _session(
        open_ids={report.analysis_id},
        shared_jobs=shared_jobs,
        jobs=[(report.analysis_id, j_shared), (report.analysis_id, j_unshared)],
    )

    partial = await analysis_facts(session, [report], viewer)
    assert partial.readable == frozenset()

    shared_jobs.add(j_unshared)
    complete = await analysis_facts(session, [report], viewer)
    assert complete.readable == frozenset({report.analysis_id})


async def test_shared_job_candidates_include_contributing_trials_and_trialless_jobs():
    """Shared-job lineage seeds include named jobs, contributing trials and
    trial-less jobs, and deduplicate repeated group and job ids."""
    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    aid, gid, jid = uuid4(), uuid4(), uuid4()
    session, lookups, _order = _session()
    await shared_analysis_grants(
        session, viewer, analysis_ids=[aid], group_ids=[gid, gid], job_ids=[jid, jid]
    )
    sql, lint_warnings = _compile_linted(lookups[0])

    assert lint_warnings == []
    assert f"ARRAY['{gid}', '{gid}']" not in sql
    assert f"ARRAY['{jid}', '{jid}']" not in sql
    shared_cte = sql.split("shared_report_jobs AS MATERIALIZED", 1)[1].split(
        "AS shared_source_trial", 1
    )[0]
    assert (
        "SELECT trials.job_id FROM analysis_group_trials "
        "JOIN trials ON trials.trial_id = analysis_group_trials.trial_id "
        "WHERE trials.job_id IS NOT NULL"
    ) in shared_cte
    assert (
        "SELECT analysis_trialless_jobs.job_id FROM analysis_trialless_jobs"
        in shared_cte
    )


async def test_two_viewers_run_one_statement_each_with_only_their_own_values() -> None:
    """The sharing statement is built once and holds no viewer or id: each call binds
    its own, and nothing of one viewer's call reaches the other's."""
    session = AsyncMock()
    session.execute.return_value = MagicMock(all=MagicMock(return_value=[]))
    calls = [
        (Principal(user_id=name, role=Role.CONTRIBUTOR), uuid4(), uuid4(), uuid4())
        for name in ("first-viewer", "second-viewer")
    ]
    for viewer, aid, gid, jid in calls:
        await shared_analysis_grants(
            session, viewer, analysis_ids=[aid], group_ids=[gid], job_ids=[jid]
        )

    sent = [call.args for call in session.execute.await_args_list]
    assert sent[0][0] is sent[1][0]
    (first, first_values), (_second, second_values) = sent
    for (viewer, *ids), values in zip(
        calls, (first_values, second_values), strict=True
    ):
        assert values == {
            "viewer_id": viewer.user_id,
            "analysis_ids": [ids[0]],
            "group_ids": [ids[1]],
            "job_ids": [ids[2]],
        }
    held = first.compile(dialect=postgresql.dialect()).params
    assert {held[name] for name in first_values} == {None}
    kept = {str(value) for value in held.values()}
    assert not kept & {str(part) for viewer, *ids in calls for part in ids}
    assert not kept & {viewer.user_id for viewer, *_ids in calls}


async def _assert_sent_as_built_alone(
    viewer: Principal, groups: list[UUID], jobs: list[UUID]
) -> None:
    """One sharing read sends exactly the SQL built for this viewer and these ids."""
    aid = uuid4()
    session, lookups, _order = _session()
    await shared_analysis_grants(
        session, viewer, analysis_ids=[aid], group_ids=groups, job_ids=jobs
    )
    fresh = _grants_query(viewer, analysis_ids=[aid], group_ids=groups, job_ids=jobs)
    assert _sql(lookups[0]) == _sql(fresh)


@pytest.mark.parametrize(("groups", "jobs"), [(1, 1), (1, 0), (0, 1)])
async def test_reused_sharing_statement_is_each_roles_own(groups, jobs) -> None:
    """For every id mix, each role in turn gets the statement built for it alone."""
    _shared_grants_statement.cache_clear()
    for role in Role:
        await _assert_sent_as_built_alone(
            Principal(user_id=f"{role}-viewer", role=role),
            [uuid4() for _ in range(groups)],
            [uuid4() for _ in range(jobs)],
        )


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.ADMIN])
async def test_reused_sharing_statement_is_each_id_mixes_own(role: Role) -> None:
    """One viewer's reads with groups, jobs or both never share a statement."""
    _shared_grants_statement.cache_clear()
    viewer = Principal(user_id="viewer", role=role)
    for groups, jobs in (([uuid4()], [uuid4()]), ([uuid4()], []), ([], [uuid4()])):
        await _assert_sent_as_built_alone(viewer, groups, jobs)
