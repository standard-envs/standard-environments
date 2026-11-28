"""Benchmark-scoped analysis listing: benchmark read gate, credited membership,
unreadable-row paging, and constant statement count."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from test_dataset_reads_api import two_publications  # noqa: F401 (fixture)

from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    AnalysisSource,
    AnalysisTarget,
    CompletedRound,
    CustomBenchmark,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

ADMIN = "dev-admin"
OWNER = "dev-contributor"
SHARE_READER = "dev-lab"
STRANGER = "dev-reviewer"
DIGEST = "sha256:" + "d" * 64


async def _task(session, owner: str) -> Task:
    """One stored task version for run-group membership and regrade rows."""
    suffix = uuid4().hex[:8]
    task = Task(
        org="test-org",
        name=f"bench-task-{suffix}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        title="Bench task",
        summary="Test task",
        contributor_id=owner,
    )
    session.add(task)
    await session.flush()
    return task


async def _custom_benchmark(
    session, owner: str, *, share_with: str | None = None
) -> CustomBenchmark:
    """A private custom benchmark, optionally shared read-only with *share_with*."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"bm-{uuid4().hex[:8]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    if share_with is not None:
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=share_with,
                granted_by=owner,
                can_edit=False,
            )
        )
        await session.flush()
    return benchmark


async def _run_group(
    session,
    owner: str,
    *,
    custom_benchmark_id: UUID | None = None,
    dataset_id: UUID | None = None,
) -> RunGroup:
    """A minimal run group attached to a custom benchmark or dataset."""
    group = RunGroup(
        custom_benchmark_id=custom_benchmark_id,
        dataset_id=dataset_id,
        dataset_manifest_digest=DIGEST,
        submitted_by=owner,
        idempotency_key=f"rg-{uuid4()}",
        request_digest=DIGEST,
        task_set_digest=DIGEST,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="docker",
    )
    session.add(group)
    await session.flush()
    return group


async def _group_job(session, group: RunGroup, task: Task, owner: str) -> JobSubmission:
    """A finished job linked to *group* via `RunGroupTask` and `RunGroupJob`."""
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=DIGEST,
        )
    )
    job = JobSubmission(
        harbor_job_config={},
        task_id=task.task_id,
        submitted_by=owner,
        status=RunStatus.SUCCEEDED,
    )
    session.add(job)
    await session.flush()
    session.add(
        RunGroupJob(
            group_id=group.group_id,
            task_id=task.task_id,
            job_id=job.job_id,
        )
    )
    await session.flush()
    return job


async def _analysis(
    session,
    *,
    target_kind: AnalysisTarget,
    submitted_by: str,
    created_at: datetime,
    group_id: UUID | None = None,
    round_id: UUID | None = None,
    round_revision: int | None = None,
    job_ids: tuple[UUID, ...] = (),
    source_ids: tuple[UUID, ...] = (),
    owner_only: bool = False,
    public_inputs: bool = True,
    producer: str = "run-analysis@0.19.0",
) -> Analysis:
    """Insert a stored READY analysis row directly with explicit timestamp."""
    row = Analysis(
        target_kind=target_kind,
        round_id=round_id,
        round_revision=round_revision,
        group_id=group_id,
        baseline_analysis_id=source_ids[0] if source_ids else None,
        manifest_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        file_count=1,
        unpacked_bytes=64,
        producer=producer,
        agent="codex",
        model="openai/gpt-6",
        status="ready",
        submitted_by=submitted_by,
        owner_only=owner_only,
        public_inputs=public_inputs,
        created_at=created_at,
    )
    session.add(row)
    await session.flush()
    for job_id in job_ids:
        session.add(AnalysisJob(analysis_id=row.analysis_id, job_id=job_id))
    for source_id in source_ids:
        session.add(
            AnalysisSource(analysis_id=row.analysis_id, source_analysis_id=source_id)
        )
    await session.flush()
    return row


async def test_stranger_gets_benchmark_refusal_not_empty_list(
    client, session, users
) -> None:
    """A stranger asking for a private benchmark's analyses gets 404, never []."""
    benchmark = await _custom_benchmark(session, OWNER)
    await session.commit()

    benchmark_read = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}", headers=as_user(STRANGER)
    )
    analyses_read = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}",
        headers=as_user(STRANGER),
    )

    assert benchmark_read.status_code == 404
    assert analyses_read.status_code == 404
    assert analyses_read.json()["detail"] == benchmark_read.json()["detail"]

    missing_dataset = uuid4()
    dataset_analyses = await client.get(
        f"/analyses?dataset_id={missing_dataset}", headers=as_user(OWNER)
    )
    assert dataset_analyses.status_code == 404
    assert dataset_analyses.json()["detail"] == f"no dataset {missing_dataset}"


async def test_custom_benchmark_lists_group_jobs_and_regrade_and_omits_comparisons(
    client, session, users
) -> None:
    """Custom benchmark list includes run_group, jobs, and regrade-credited jobs;
    respects owner_only; excludes comparisons, refinements, and other benchmarks."""
    task = await _task(session, OWNER)
    benchmark = await _custom_benchmark(session, OWNER, share_with=SHARE_READER)
    other_benchmark = await _custom_benchmark(session, OWNER)
    group = await _run_group(session, OWNER, custom_benchmark_id=benchmark.benchmark_id)
    other_group = await _run_group(
        session, OWNER, custom_benchmark_id=other_benchmark.benchmark_id
    )
    job = await _group_job(session, group, task, OWNER)
    other_job = await _group_job(session, other_group, task, OWNER)

    # A real regrade job (not in RunGroupJob) linked to the root trial of *job* so
    # score projection sets TrialOutcome.root_agent_job_id = job.job_id.
    session.add(Job(job_id=job.job_id, harbor_payload={}))
    await session.flush()
    root_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=root_trial_id,
            job_id=job.job_id,
            trial_name="root-trial",
            task_id=task.task_id,
            task_name=f"{task.org}/{task.name}",
            agent_name="codex",
            submitted_by=OWNER,
            credential_source=CredentialSource.BYO_OAUTH,
            harbor_payload={},
        )
    )
    await session.flush()
    regrade_job = JobSubmission(
        harbor_job_config={},
        task_id=task.task_id,
        submitted_by=OWNER,
        status=RunStatus.SUCCEEDED,
        retry_of_trial_id=root_trial_id,
        source_agent_job_id=job.job_id,
    )
    session.add(regrade_job)
    await session.flush()
    session.add(Job(job_id=regrade_job.job_id, harbor_payload={}))
    await session.flush()
    regrade_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=regrade_trial_id,
            job_id=regrade_job.job_id,
            trial_name="regrade-trial",
            task_id=task.task_id,
            task_name=f"{task.org}/{task.name}",
            agent_name="codex",
            submitted_by=OWNER,
            credential_source=CredentialSource.BYO_OAUTH,
            harbor_payload={},
        )
    )
    await session.flush()

    t0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    rg_report = await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=OWNER,
        group_id=group.group_id,
        created_at=t0,
    )
    owner_only_report = await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=ADMIN,
        group_id=group.group_id,
        owner_only=True,
        public_inputs=False,
        created_at=t0 + timedelta(minutes=1),
    )
    jobs_report = await _analysis(
        session,
        target_kind=AnalysisTarget.JOBS,
        submitted_by=OWNER,
        job_ids=(job.job_id,),
        created_at=t0 + timedelta(minutes=2),
    )
    regrade_report = await _analysis(
        session,
        target_kind=AnalysisTarget.JOBS,
        submitted_by=OWNER,
        job_ids=(regrade_job.job_id,),
        created_at=t0 + timedelta(minutes=3),
    )
    # Comparison and other-benchmark report must stay out.
    await _analysis(
        session,
        target_kind=AnalysisTarget.COMPARISON,
        submitted_by=OWNER,
        source_ids=(rg_report.analysis_id, jobs_report.analysis_id),
        created_at=t0 + timedelta(minutes=4),
    )
    await _analysis(
        session,
        target_kind=AnalysisTarget.JOBS,
        submitted_by=OWNER,
        job_ids=(other_job.job_id,),
        created_at=t0 + timedelta(minutes=5),
    )
    await session.commit()

    admin_res = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}",
        headers=as_user(ADMIN),
    )
    assert admin_res.status_code == 200, admin_res.text
    assert [row["analysis_id"] for row in admin_res.json()] == [
        str(regrade_report.analysis_id),
        str(jobs_report.analysis_id),
        str(owner_only_report.analysis_id),
        str(rg_report.analysis_id),
    ]

    # Owner cannot see admin's owner_only report.
    owner_res = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}",
        headers=as_user(OWNER),
    )
    assert owner_res.status_code == 200, owner_res.text
    assert [row["analysis_id"] for row in owner_res.json()] == [
        str(regrade_report.analysis_id),
        str(jobs_report.analysis_id),
        str(rg_report.analysis_id),
    ]


async def test_dataset_lists_round_group_and_jobs_analyses(
    client,
    session,
    users,
    two_publications,  # noqa: F811
) -> None:
    """Dataset list returns round, run_group, and jobs reports newest first."""
    dataset_id = two_publications["alpha"]
    other_dataset_id = two_publications["beta"]
    task = await _task(session, OWNER)
    group = await _run_group(session, OWNER, dataset_id=dataset_id)
    other_group = await _run_group(session, OWNER, dataset_id=other_dataset_id)
    job = await _group_job(session, group, task, OWNER)
    other_job = await _group_job(session, other_group, task, OWNER)
    t0 = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
    completed_round = CompletedRound(
        dataset_id=dataset_id,
        config_digest="sha256:" + "1" * 64,
        round_pool="attested",
        round_number=1,
        member_trial_ids=[uuid4()],
        membership_digest=DIGEST,
        revision=3,
        completed_at=t0,
    )
    session.add(completed_round)
    await session.flush()
    round_old = await _analysis(
        session,
        target_kind=AnalysisTarget.ROUND,
        submitted_by=ADMIN,
        round_id=completed_round.round_id,
        round_revision=1,
        created_at=t0,
    )
    rg_report = await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=ADMIN,
        group_id=group.group_id,
        created_at=t0 + timedelta(minutes=1),
    )
    jobs_report = await _analysis(
        session,
        target_kind=AnalysisTarget.JOBS,
        submitted_by=ADMIN,
        job_ids=(job.job_id,),
        created_at=t0 + timedelta(minutes=2),
    )
    await _analysis(
        session,
        target_kind=AnalysisTarget.JOBS,
        submitted_by=ADMIN,
        job_ids=(other_job.job_id,),
        created_at=t0 + timedelta(minutes=3),
    )
    await session.commit()

    res = await client.get(f"/analyses?dataset_id={dataset_id}", headers=as_user(ADMIN))
    assert res.status_code == 200, res.text
    assert [row["analysis_id"] for row in res.json()] == [
        str(jobs_report.analysis_id),
        str(rg_report.analysis_id),
        str(round_old.analysis_id),
    ]


async def test_cursor_paging_skips_unreadable_rows_between_readable_ones(
    client, session, users
) -> None:
    """When unreadable rows sit between readable ones, a page still fills to limit
    and the next page resumes cleanly with no count or duplicate."""
    benchmark = await _custom_benchmark(session, OWNER)
    group = await _run_group(session, OWNER, custom_benchmark_id=benchmark.benchmark_id)
    t0 = datetime(2026, 11, 22, 8, 0, tzinfo=UTC)
    r1 = await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=OWNER,
        group_id=group.group_id,
        created_at=t0,
    )
    await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=ADMIN,
        group_id=group.group_id,
        owner_only=True,
        public_inputs=False,
        created_at=t0 + timedelta(minutes=1),
    )
    r2 = await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=OWNER,
        group_id=group.group_id,
        created_at=t0 + timedelta(minutes=2),
    )
    await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=ADMIN,
        group_id=group.group_id,
        owner_only=True,
        public_inputs=False,
        created_at=t0 + timedelta(minutes=3),
    )
    r3 = await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=OWNER,
        group_id=group.group_id,
        created_at=t0 + timedelta(minutes=4),
    )
    await session.commit()

    page1 = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=2",
        headers=as_user(OWNER),
    )
    assert page1.status_code == 200, page1.text
    rows1 = page1.json()
    assert isinstance(rows1, list)
    assert [row["analysis_id"] for row in rows1] == [
        str(r3.analysis_id),
        str(r2.analysis_id),
    ]

    cursor = f"{rows1[-1]['created_at']}|{rows1[-1]['analysis_id']}"
    page2 = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=2&before={cursor}",
        headers=as_user(OWNER),
    )
    assert page2.status_code == 200, page2.text
    assert [row["analysis_id"] for row in page2.json()] == [str(r1.analysis_id)]


async def test_benchmark_list_rejects_contradictory_params_and_bad_cursor(
    client, session, users
) -> None:
    """Benchmark params cannot mix with other targets, comparisons, or bad cursors."""
    benchmark = await _custom_benchmark(session, OWNER)
    group = await _run_group(session, OWNER, custom_benchmark_id=benchmark.benchmark_id)
    await session.commit()

    for query in (
        f"custom_benchmark_id={benchmark.benchmark_id}&group_id={group.group_id}",
        f"custom_benchmark_id={benchmark.benchmark_id}&dataset_id={uuid4()}",
        f"custom_benchmark_id={benchmark.benchmark_id}&comparisons=true",
        f"custom_benchmark_id={benchmark.benchmark_id}&before=not-a-cursor",
    ):
        res = await client.get(f"/analyses?{query}", headers=as_user(OWNER))
        assert res.status_code == 422, (query, res.status_code, res.text)


async def test_benchmark_list_statement_count_is_constant_from_1_to_30_reports(
    client, session, users
) -> None:
    """Statement count does not grow between 1 and 30 reports on a benchmark."""
    benchmark = await _custom_benchmark(session, OWNER)
    group = await _run_group(session, OWNER, custom_benchmark_id=benchmark.benchmark_id)
    t0 = datetime(2026, 11, 23, 8, 0, tzinfo=UTC)
    await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=OWNER,
        group_id=group.group_id,
        created_at=t0,
    )
    await session.commit()

    # Warm up auth/user lookup once before counting steady-state SQL statements.
    warm = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=50",
        headers=as_user(OWNER),
    )
    assert warm.status_code == 200, warm.text

    connection = await session.connection()
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        """Count SQL SELECT statements issued by GET /analyses."""
        if statement.lstrip().lower().startswith("select"):
            statements.append(statement)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await session.commit()
        session.expunge_all()
        statements.clear()
        res_1 = await client.get(
            f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=50",
            headers=as_user(OWNER),
        )
        assert res_1.status_code == 200, res_1.text
        assert len(res_1.json()) == 1
        count_1 = len(statements)

        for idx in range(1, 30):
            await _analysis(
                session,
                target_kind=AnalysisTarget.RUN_GROUP,
                submitted_by=OWNER,
                group_id=group.group_id,
                created_at=t0 + timedelta(minutes=idx),
            )
        await session.commit()

        session.expunge_all()
        statements.clear()
        res_30 = await client.get(
            f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=50",
            headers=as_user(OWNER),
        )
        assert res_30.status_code == 200, res_30.text
        assert len(res_30.json()) == 30
        count_30 = len(statements)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)

    print(f"benchmark_list_statements: 1_report={count_1}, 30_reports={count_30}")
    assert count_30 == count_1, f"1 report={count_1} statements, 30 reports={count_30}"


async def test_non_admin_skips_many_unreadable_public_input_reports_in_sql(
    client,
    session,
    users,
    two_publications,  # noqa: F811
) -> None:
    """Newer unreadable public_inputs reports are prefiltered in SQL before batching."""
    dataset_id = two_publications["alpha"]
    task = await _task(session, OWNER)
    owner_group = await _run_group(session, OWNER, dataset_id=dataset_id)
    admin_group = await _run_group(session, ADMIN, dataset_id=dataset_id)
    admin_job = await _group_job(session, admin_group, task, ADMIN)
    t0 = datetime(2026, 11, 24, 8, 0, tzinfo=UTC)
    mine = await _analysis(
        session,
        target_kind=AnalysisTarget.RUN_GROUP,
        submitted_by=OWNER,
        group_id=owner_group.group_id,
        created_at=t0,
    )
    await session.commit()

    warm = await client.get(
        f"/analyses?dataset_id={dataset_id}&limit=26", headers=as_user(OWNER)
    )
    assert warm.status_code == 200, warm.text

    connection = await session.connection()
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        """Count SQL SELECT statements issued by GET /analyses."""
        if statement.lstrip().lower().startswith("select"):
            statements.append(statement)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await session.commit()
        session.expunge_all()
        statements.clear()
        res_base = await client.get(
            f"/analyses?dataset_id={dataset_id}&limit=26", headers=as_user(OWNER)
        )
        assert [row["analysis_id"] for row in res_base.json()] == [
            str(mine.analysis_id)
        ]
        count_base = len(statements)

        for idx in range(1, 61):
            await _analysis(
                session,
                target_kind=AnalysisTarget.JOBS
                if idx % 2 == 0
                else AnalysisTarget.RUN_GROUP,
                submitted_by=ADMIN,
                group_id=admin_group.group_id if idx % 2 == 1 else None,
                job_ids=(admin_job.job_id,) if idx % 2 == 0 else (),
                public_inputs=True,
                created_at=t0 + timedelta(minutes=idx),
            )
        await session.commit()

        session.expunge_all()
        statements.clear()
        res_busy = await client.get(
            f"/analyses?dataset_id={dataset_id}&limit=26", headers=as_user(OWNER)
        )
        assert res_busy.status_code == 200, res_busy.text
        assert [row["analysis_id"] for row in res_busy.json()] == [
            str(mine.analysis_id)
        ]
        count_busy = len(statements)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)

    assert count_busy == count_base, (
        f"base={count_base} statements, with 60 unreadable={count_busy}"
    )
