"""A committed move of a job to `failed` logs one line the production alert counts."""

import logging
from uuid import uuid4

import pytest

from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus


def _failure_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The `job failed` records the session hook wrote."""
    return [
        record
        for record in caplog.records
        if record.name == "ge_api.db.session"
        and record.getMessage().startswith("job failed ")
    ]


async def _running_job(session, users, **columns) -> JobSubmission:
    """A running job, committed so the next change is the one under test."""
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by=users["contributor"],
        status=RunStatus.RUNNING,
        harbor_job_config={},
        environment="gcpbatch",
        **columns,
    )
    session.add(job)
    await session.commit()
    return job


async def test_committed_failure_logs_one_line(session, users, caplog):
    """A committed move to failed logs one WARNING line naming the job and reason."""
    job = await _running_job(session, users)
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")

    job.status = RunStatus.FAILED
    job.failure_stage = "agent"
    job.failure_reason = "runner_image_preparation_failed"
    job.failure_retryable = False
    await session.commit()

    [record] = _failure_lines(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"job failed job_id={job.job_id} kind=harbor_run lane=gcpbatch "
        "reason=runner_image_preparation_failed retryable=False stage=agent"
    )


async def test_rolled_back_failure_logs_nothing(session, users, caplog):
    """A failure rolled back before commit never logs, even on a later commit."""
    job = await _running_job(session, users)
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")

    job.status = RunStatus.FAILED
    await session.flush()
    await session.rollback()
    await session.commit()

    assert _failure_lines(caplog) == []


async def test_already_failed_job_logs_nothing_on_other_changes(session, users, caplog):
    """Editing an already-failed job logs nothing more."""
    job = await _running_job(session, users)
    job.status = RunStatus.FAILED
    await session.commit()
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")
    caplog.clear()

    job.last_error = "operator note"
    await session.commit()

    assert _failure_lines(caplog) == []


async def test_two_failures_in_one_commit_log_two_lines(session, users, caplog):
    """Each job failed in one transaction gets its own line."""
    first = await _running_job(session, users)
    second = await _running_job(session, users)
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")

    first.status = RunStatus.FAILED
    second.status = RunStatus.FAILED
    await session.commit()

    logged = {record.getMessage().split()[2] for record in _failure_lines(caplog)}
    assert logged == {f"job_id={first.job_id}", f"job_id={second.job_id}"}


async def test_failure_without_reason_names_its_kind(session, users, caplog):
    """A kind that records no reason logs `reason=none` with its kind."""
    job = await _running_job(session, users, kind="image_build")
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")

    job.status = RunStatus.FAILED
    await session.commit()

    [record] = _failure_lines(caplog)
    assert "kind=image_build " in record.getMessage()
    assert " reason=none " in record.getMessage()


async def test_imported_external_failure_logs_nothing(session, users, caplog):
    """A CLI-imported run that failed elsewhere is history, not a production failure."""
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")
    session.add(
        JobSubmission(
            job_id=uuid4(),
            submitted_by=users["contributor"],
            status=RunStatus.FAILED,
            harbor_job_config={},
            environment="docker",
            orchestration="external",
        )
    )
    await session.commit()

    assert _failure_lines(caplog) == []


async def test_failure_in_a_released_savepoint_waits_for_the_outer_commit(
    session, users, caplog
):
    """Releasing a savepoint is not a commit: an outer rollback leaves no line."""
    job = await _running_job(session, users)
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")
    await session.begin()

    async with session.begin_nested():
        job.status = RunStatus.FAILED
    assert _failure_lines(caplog) == []
    await session.rollback()

    assert _failure_lines(caplog) == []


async def test_a_rolled_back_savepoint_keeps_the_outer_failure(session, users, caplog):
    """Rolling back a later savepoint drops its own changes, not the outer failure."""
    failed = await _running_job(session, users)
    other = await _running_job(session, users)
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")
    caplog.clear()

    failed.status = RunStatus.FAILED
    await session.flush()
    savepoint = await session.begin_nested()
    other.status = RunStatus.FAILED
    await session.flush()
    await savepoint.rollback()
    await session.commit()

    lines = [record.getMessage() for record in _failure_lines(caplog)]
    assert [line.split()[2] for line in lines] == [f"job_id={failed.job_id}"]


async def test_a_failure_undone_before_commit_logs_nothing(session, users, caplog):
    """A job flushed as failed, then moved on before commit, did not fail."""
    job = await _running_job(session, users)
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")
    caplog.clear()

    job.status = RunStatus.FAILED
    await session.flush()
    job.status = RunStatus.RUNNING
    await session.commit()

    assert _failure_lines(caplog) == []


async def test_the_line_carries_the_failure_message_after_the_metric_labels(
    session, users, caplog
):
    """Triage reads this line to learn why a job failed; the reason alone cannot tell a
    429 quota from a timeout, so the stored message rides last, quoted and scrubbed."""
    job = await _running_job(session, users)
    caplog.set_level(logging.WARNING, logger="ge_api.db.session")

    job.status = RunStatus.FAILED
    job.failure_stage = "agent"
    job.failure_reason = "agent_environment_error"
    job.failure_retryable = True
    job.last_error = "AgentSetupTimeoutError: Agent setup timed out after 360.0 seconds"
    await session.commit()

    [record] = _failure_lines(caplog)
    assert record.getMessage() == (
        f"job failed job_id={job.job_id} kind=harbor_run lane=gcpbatch "
        "reason=agent_environment_error retryable=True stage=agent "
        'error="AgentSetupTimeoutError: Agent setup timed out after 360.0 seconds"'
    )
