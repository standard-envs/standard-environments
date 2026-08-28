"""Database guarantees for immutable projections of historical CLI jobs."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import (
    CLI_TASK_RUN,
    CLI_TRIAL_ANALYSIS,
    CanonicalDatasetPublication,
    CliJobImport,
    Dataset,
    JobSubmission,
    Task,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.ports.runner import RunStatus


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _commit(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:40]


@asynccontextmanager
async def _rejects(session, *, match: str):
    savepoint = await session.begin_nested()
    try:
        yield
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        assert match in str(exc).lower(), f"expected {match!r} in: {exc}"
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected the database to reject this write")


async def _canonical_target(session, *, seed: str) -> tuple[Task, UUID]:
    dataset = Dataset(
        name=f"dataset-{seed}",
        org="harbor",
        version="1.0.0",
        content_hash=_digest(seed + "-dataset"),
        task_count=1,
    )
    task = Task(
        org="harbor",
        name=f"task-{seed}",
        version=1,
        digest=_digest(seed + "-task"),
        contributor_id="dev-admin",
        title=f"Task {seed}",
        domain="science",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    session.add_all([dataset, task])
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=_commit(seed),
            manifest_digest=_digest(seed + "-manifest"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="0.4.1",
            converter_source_commit=_commit(seed + "-converter"),
            converter_mapping_digest=_digest(seed + "-mapping"),
            harbor_version="1.2.3",
            source_upstream=f"https://example.invalid/{seed}",
            source_digest=_digest(seed + "-source"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by="dev-admin",
        )
    )
    await session.flush()
    return task, dataset.dataset_id


async def _job(session, *, task_id: UUID | None, kind: str) -> JobSubmission:
    job = JobSubmission(
        job_id=uuid4(),
        kind=kind,
        task_id=task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    return job


async def test_task_run_projection_pins_exact_canonical_attribution(
    session, users
) -> None:
    task, dataset_id = await _canonical_target(session, seed="task-run")
    job = await _job(session, task_id=task.task_id, kind="harbor_run")

    record = CliJobImport(
        job_id=job.job_id,
        projection_kind=CLI_TASK_RUN,
        source_harbor_job_id=uuid4(),
        source_trial_id=uuid4(),
        source_job_digest=_digest("source-job"),
        source_trial_digest=_digest("source-trial"),
        source_report_digest=None,
        executed_task_digest=_digest("historical-task"),
        canonical_task_id=task.task_id,
        canonical_task_digest=task.digest,
        dataset_id=dataset_id,
        artifact_ref="genebench-pro/2026-08-25__22-02-16/trial-a",
        importer_version="cli-history/v1",
    )
    session.add(record)
    await session.flush()

    assert record.job_id == job.job_id
    assert record.canonical_task_digest == task.digest


async def test_analysis_projection_pins_exact_canonical_task_attribution(
    session, users
) -> None:
    task, dataset_id = await _canonical_target(session, seed="analysis")
    job = await _job(session, task_id=task.task_id, kind="trial_analyze")
    record = CliJobImport(
        job_id=job.job_id,
        projection_kind=CLI_TRIAL_ANALYSIS,
        source_harbor_job_id=uuid4(),
        source_trial_id=uuid4(),
        source_job_digest=_digest("analysis-job"),
        source_trial_digest=_digest("analysis-trial"),
        source_report_digest=_digest("analysis-report"),
        canonical_task_id=task.task_id,
        canonical_task_digest=task.digest,
        dataset_id=dataset_id,
        artifact_ref="genebench-pro/analyze/2026-08-25__22-49-56/trial-a",
        importer_version="cli-history/v1",
    )
    session.add(record)
    await session.flush()

    assert record.canonical_task_id == task.task_id
    assert record.canonical_task_digest == task.digest
    assert record.dataset_id == dataset_id


@pytest.mark.parametrize(
    "missing_field",
    [
        "executed_task_digest",
        "canonical_task_id",
        "canonical_task_digest",
        "dataset_id",
    ],
)
async def test_task_run_projection_requires_complete_attribution(
    session, users, missing_field: str
) -> None:
    task, dataset_id = await _canonical_target(session, seed=missing_field)
    job = await _job(session, task_id=task.task_id, kind="harbor_run")
    values = {
        "executed_task_digest": _digest("executed"),
        "canonical_task_id": task.task_id,
        "canonical_task_digest": task.digest,
        "dataset_id": dataset_id,
    }
    values[missing_field] = None

    async with _rejects(session, match="projection_shape"):
        session.add(
            CliJobImport(
                job_id=job.job_id,
                projection_kind=CLI_TASK_RUN,
                source_harbor_job_id=uuid4(),
                source_trial_id=uuid4(),
                source_job_digest=_digest("source-job-" + missing_field),
                source_trial_digest=_digest("source-trial-" + missing_field),
                source_report_digest=None,
                artifact_ref=f"dataset/job/{missing_field}",
                importer_version="cli-history/v1",
                **values,
            )
        )


@pytest.mark.parametrize(
    "missing_field", ["canonical_task_id", "canonical_task_digest", "dataset_id"]
)
async def test_analysis_projection_requires_complete_task_attribution(
    session, users, missing_field: str
) -> None:
    task, dataset_id = await _canonical_target(session, seed="analysis-shape")
    job = await _job(session, task_id=task.task_id, kind="trial_analyze")
    values = {
        "canonical_task_id": task.task_id,
        "canonical_task_digest": task.digest,
        "dataset_id": dataset_id,
    }
    values[missing_field] = None

    async with _rejects(session, match="projection_shape"):
        session.add(
            CliJobImport(
                job_id=job.job_id,
                projection_kind=CLI_TRIAL_ANALYSIS,
                source_harbor_job_id=uuid4(),
                source_trial_id=uuid4(),
                source_job_digest=_digest("analysis-shape-job"),
                source_trial_digest=_digest("analysis-shape-trial"),
                source_report_digest=_digest("analysis-shape-report"),
                artifact_ref="dataset/analyze/job/trial",
                importer_version="cli-history/v1",
                **values,
            )
        )


async def test_analysis_projection_requires_report_digest(session, users) -> None:
    task, dataset_id = await _canonical_target(session, seed="analysis-report")
    job = await _job(session, task_id=task.task_id, kind="trial_analyze")

    async with _rejects(session, match="projection_shape"):
        session.add(
            CliJobImport(
                job_id=job.job_id,
                projection_kind=CLI_TRIAL_ANALYSIS,
                source_harbor_job_id=uuid4(),
                source_trial_id=uuid4(),
                source_job_digest=_digest("missing-report-job"),
                source_trial_digest=_digest("missing-report-trial"),
                source_report_digest=None,
                canonical_task_id=task.task_id,
                canonical_task_digest=task.digest,
                dataset_id=dataset_id,
                artifact_ref="dataset/analyze/missing-report/trial",
                importer_version="cli-history/v1",
            )
        )


async def test_source_trial_can_only_be_projected_once(session, users) -> None:
    task, dataset_id = await _canonical_target(session, seed="duplicate")
    source_trial_id = uuid4()

    for ordinal in range(2):
        job = await _job(session, task_id=task.task_id, kind="harbor_run")
        record = CliJobImport(
            job_id=job.job_id,
            projection_kind=CLI_TASK_RUN,
            source_harbor_job_id=uuid4(),
            source_trial_id=source_trial_id,
            source_job_digest=_digest(f"duplicate-job-{ordinal}"),
            source_trial_digest=_digest("duplicate-trial"),
            source_report_digest=None,
            executed_task_digest=_digest("duplicate-executed"),
            canonical_task_id=task.task_id,
            canonical_task_digest=task.digest,
            dataset_id=dataset_id,
            artifact_ref=f"dataset/job/trial-{ordinal}",
            importer_version="cli-history/v1",
        )
        if ordinal == 0:
            session.add(record)
            await session.flush()
        else:
            async with _rejects(session, match="source_trial_id"):
                session.add(record)
