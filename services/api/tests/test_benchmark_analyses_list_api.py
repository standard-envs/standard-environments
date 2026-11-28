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
    analysis_id: UUID | None = None,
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
        analysis_id=analysis_id or uuid4(),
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

    # A read-only share reader passes the benchmark gate and sees shared reports only.
    shared_res = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}",
        headers=as_user(SHARE_READER),
    )
    assert shared_res.status_code == 200, shared_res.text
    assert [row["analysis_id"] for row in shared_res.json()] == [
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
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=2&cursor={cursor}",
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
        f"custom_benchmark_id={benchmark.benchmark_id}&cursor=not-a-cursor",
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


async def test_benchmark_analyses_subject_follows_benchmark_read_gate(
    session,
    users,
    two_publications,  # noqa: F811
) -> None:
    """`benchmark_analyses:<id>` admits readers of published datasets and readable
    benchmarks, and drops strangers on a private benchmark."""
    from ge_api.services.live_changes import readable_subjects
    from ge_core.ports.identity import Principal, Role

    benchmark = await _custom_benchmark(session, OWNER, share_with=SHARE_READER)
    await session.commit()
    dataset_id = two_publications["alpha"]
    subjects = [
        f"benchmark_analyses:{dataset_id}",
        f"benchmark_analyses:{benchmark.benchmark_id}",
    ]

    share_reader = Principal(user_id=SHARE_READER, role=Role.CONTRIBUTOR)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    assert await readable_subjects(session, share_reader, subjects) == frozenset(
        subjects
    )
    assert await readable_subjects(session, stranger, subjects) == frozenset(
        {f"benchmark_analyses:{dataset_id}"}
    )


async def test_analysis_create_and_delete_notify_benchmark_analyses_subject(
    isolated_engine, tmp_path
) -> None:
    """Creating (for both run-group and group-less jobs reports) and deleting a report
    emits `benchmark_analyses:<benchmark_id>` on PG live_changes with no DB trigger."""
    import io
    import tarfile

    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_live_changes import _heard, _sent

    from ge_api.services.analyses import resolve_target, store_analysis, target_spec
    from ge_api.services.analysis_deletion import (
        delete_analysis,
        preview_analysis_deletion,
    )
    from ge_api.testing import seed_dev_users
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    storage = LocalFileStorage(tmp_path / "cas")
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)

    async def _body():
        """Async chunk iterator of a minimal valid `.tar.gz` report archive."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            payload = b"# Summary\n\nAll clear.\n"
            info = tarfile.TarInfo("SUMMARY.md")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        yield buf.getvalue()

    async with factory() as writer:
        await seed_dev_users(writer)
        benchmark = await _custom_benchmark(writer, OWNER, share_with=SHARE_READER)
        task = await _task(writer, OWNER)
        group = await _run_group(
            writer, OWNER, custom_benchmark_id=benchmark.benchmark_id
        )
        job = await _group_job(writer, group, task, OWNER)
        await writer.commit()

        subject = f"benchmark_analyses:{benchmark.benchmark_id}"
        # Built while the rows are loaded: an upload's rollback expires them.
        group_spec = target_spec(round_id=None, group_id=group.group_id, job_ids=[])
        jobs_spec = target_spec(round_id=None, group_id=None, job_ids=[job.job_id])
        async with _heard(isolated_engine) as heard:
            # 1. Run-group analysis uploaded by OWNER -> notifies benchmark subject.
            group_row = await store_analysis(
                writer,
                storage,
                group_spec,
                _body(),
                principal=owner,
                producer="test@1.0",
                model=None,
                revision=None,
                key_prefix="ge_",
                started=await resolve_target(
                    writer, group_spec, owner, finished_only=True
                ),
            )
            assert subject in await _sent(writer, heard)

            # 2. Group-less jobs analysis uploaded by OWNER -> notifies benchmark.
            jobs_row = await store_analysis(
                writer,
                storage,
                jobs_spec,
                _body(),
                principal=owner,
                producer="test@1.0",
                model=None,
                revision=None,
                key_prefix="ge_",
                started=await resolve_target(
                    writer, jobs_spec, owner, finished_only=True
                ),
            )
            assert subject in await _sent(writer, heard)

            # 3. Deleting the group-less jobs analysis -> notifies benchmark.
            jobs_preview = await preview_analysis_deletion(writer, jobs_row, owner)
            await delete_analysis(
                writer, jobs_row, owner, jobs_preview.preview_token, None
            )
            assert subject in await _sent(writer, heard)

            # 4. Deleting the run-group analysis -> notifies benchmark. The jobs
            # upload's rollback expired the row, so it is read again, as the route does.
            await writer.refresh(group_row)
            group_preview = await preview_analysis_deletion(writer, group_row, owner)
            await delete_analysis(
                writer, group_row, owner, group_preview.preview_token, None
            )
            assert subject in await _sent(writer, heard)


async def test_cursor_paging_breaks_tied_timestamps_by_analysis_id(
    client, session, users
) -> None:
    """Reports sharing one created_at on both sides of a cursor page in strict
    descending (created_at, analysis_id) order with no gaps or duplicates."""
    benchmark = await _custom_benchmark(session, OWNER)
    group = await _run_group(session, OWNER, custom_benchmark_id=benchmark.benchmark_id)
    tied = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    ids = sorted([uuid4(), uuid4(), uuid4()])
    for analysis_id in ids:
        await _analysis(
            session,
            analysis_id=analysis_id,
            target_kind=AnalysisTarget.RUN_GROUP,
            submitted_by=OWNER,
            group_id=group.group_id,
            created_at=tied,
        )
    await session.commit()

    page1 = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=2",
        headers=as_user(OWNER),
    )
    assert page1.status_code == 200, page1.text
    rows1 = page1.json()
    assert [row["analysis_id"] for row in rows1] == [str(ids[2]), str(ids[1])]

    cursor = f"{rows1[-1]['created_at']}|{rows1[-1]['analysis_id']}"
    page2 = await client.get(
        f"/analyses?custom_benchmark_id={benchmark.benchmark_id}&limit=2&cursor={cursor}",
        headers=as_user(OWNER),
    )
    assert page2.status_code == 200, page2.text
    rows2 = page2.json()
    assert [row["analysis_id"] for row in rows2] == [str(ids[0])]
    assert [row["analysis_id"] for row in rows1 + rows2] == [
        str(ids[2]),
        str(ids[1]),
        str(ids[0]),
    ]


async def test_launch_finish_and_round_report_notify_benchmark_analyses(
    isolated_engine, tmp_path, monkeypatch
) -> None:
    """Launching a plugin run, filing its finished report, and storing a round report
    each emit `benchmark_analyses:<owner_id>` on PG live_changes."""
    import io
    import tarfile
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_dataset_reads_api import _bind_app_component, _member, _publication
    from test_live_changes import _heard, _sent

    from ge_api.analysis_targets import PluginLaunch
    from ge_api.db.tables import PluginSettings, UserCredential
    from ge_api.services import plugin_runs
    from ge_api.services.analyses import resolve_target, store_analysis, target_spec
    from ge_api.services.plugin_results import file_plugin_result
    from ge_api.settings import ApiSettings
    from ge_api.testing import seed_dev_users
    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import CONTENT_TYPE, LayerEntry, encode_layer_manifest
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.plugin_exec import PluginResult
    from ge_core.ports.identity import Principal, Role

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """Admit every model for the selected credential in this listener test."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    storage = LocalFileStorage(tmp_path / "cas")
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    api_settings = ApiSettings()
    services = SimpleNamespace(
        storage=storage,
        secrets=None,
        settings=SimpleNamespace(secrets=SimpleNamespace(live_probe=False)),
    )

    async def _body():
        """Async chunk iterator of a minimal valid `.tar.gz` report archive."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            payload = b"# Summary\n\nAll clear.\n"
            info = tarfile.TarInfo("SUMMARY.md")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        yield buf.getvalue()

    async with factory() as writer:
        await seed_dev_users(writer)
        benchmark = await _custom_benchmark(writer, OWNER, share_with=SHARE_READER)
        group = await _run_group(
            writer, OWNER, custom_benchmark_id=benchmark.benchmark_id
        )
        cred = UserCredential(
            user_id=ADMIN,
            provider=CredentialProvider.ANTIGRAVITY,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            label="agy-test",
            secret_ref=f"file:{uuid4().hex}",
            fingerprint=f"fp-{uuid4().hex}",
            hint="auth.json",
        )
        writer.add(cred)
        await writer.flush()
        writer.add(
            PluginSettings(
                plugin="run-analysis",
                launch=PluginLaunch.ADMINS,
                agent="antigravity-cli",
                model="gemini-4-argon",
                credential_id=cred.credential_id,
                updated_by=ADMIN,
            )
        )
        dataset_id = await _publication(
            writer,
            name="test-org/listener-ds",
            org="test-org",
            version="1.0",
            seed="a",
            task_count=1,
        )
        await _member(writer, dataset_id, ordinal=0, seed="a")
        await _bind_app_component(writer, dataset_id)
        completed_round = CompletedRound(
            dataset_id=dataset_id,
            config_digest="sha256:" + "2" * 64,
            round_pool="attested",
            round_number=1,
            member_trial_ids=[uuid4()],
            membership_digest=DIGEST,
            revision=1,
            completed_at=datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
        )
        writer.add(completed_round)
        await writer.commit()

        bm_subject = f"benchmark_analyses:{benchmark.benchmark_id}"
        ds_subject = f"benchmark_analyses:{dataset_id}"
        async with _heard(isolated_engine) as heard:
            # 1. Launching a plugin run emits benchmark_analyses:<benchmark_id>.
            launched = await plugin_runs.launch_plugin_run(
                writer,
                services,  # type: ignore[arg-type]
                api_settings,
                target_spec(round_id=None, group_id=group.group_id, job_ids=[]),
                admin,
                "run-analysis",
                catalogs=None,
            )
            assert bm_subject in await _sent(writer, heard)

            # 2. Filing the finished result emits benchmark_analyses:<benchmark_id>.
            summary_bytes = b"# Summary\n\nFinished.\n"
            summary_obj = await storage.put_bytes(
                summary_bytes, content_type="text/markdown"
            )
            layer_bytes = encode_layer_manifest(
                [
                    LayerEntry(
                        path="SUMMARY.md",
                        size=len(summary_bytes),
                        digest=summary_obj.digest,
                    )
                ]
            )
            layer_obj = await storage.put_bytes(layer_bytes, content_type=CONTENT_TYPE)
            filed = await file_plugin_result(
                writer,
                storage,
                launched.analysis_id,
                state=ExecutionState.SUCCEEDED,
                message=None,
                result=PluginResult(exit_code=0, report=layer_obj.digest),
            )
            assert filed is not None and filed.status == "ready"
            assert bm_subject in await _sent(writer, heard)

            # 3. Storing a round report emits benchmark_analyses:<dataset_id>.
            round_spec = target_spec(
                round_id=completed_round.round_id, group_id=None, job_ids=[]
            )
            await store_analysis(
                writer,
                storage,
                round_spec,
                _body(),
                principal=admin,
                producer="test@1.0",
                model=None,
                revision=None,
                key_prefix="ge_",
                started=await resolve_target(
                    writer, round_spec, admin, finished_only=True
                ),
            )
            assert ds_subject in await _sent(writer, heard)
