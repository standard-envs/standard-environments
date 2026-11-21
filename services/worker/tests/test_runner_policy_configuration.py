"""A worker-local publication-key fault cannot poison controller-selected jobs."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from test_runner_selected_policy import prepared_job, selected, worker

from ge_api.db.tables import RunnerPreparationPolicy
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.runner_images import (
    RunnerImageRequest,
    RunnerPreparationFailed,
    RunnerPreparationPending,
    prepare_before_launch,
)
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_worker.service import HOLD_RETRY
from ge_worker.testing import batch_handle_json


def test_mise_worker_loads_local_admission_path(tmp_path):
    """The documented worker command loads .env without exposing a private PEM."""
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    task = root.joinpath("mise.toml").read_text().split("[tasks.worker]", 1)[1]
    tmp_path.joinpath("mise.toml").write_text(
        "[tasks.worker]" + task.split("[tasks.migrate]", 1)[0]
    )
    key = tmp_path / "recovery-private.pem"
    tmp_path.joinpath(".env").write_text(
        f"GE_RUNNER_ADMISSION_PRIVATE_KEY_FILE='{key}'\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(
        '#!/bin/sh\ntest "$GE_RUNNER_PUBLICATION__ADMISSION_SIGNING_KEY_FILE" '
        f'= "{key}"\n'
    )
    uv.chmod(0o755)
    result = subprocess.run(
        ["mise", "run", "worker"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "MISE_TRUSTED_CONFIG_PATHS": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
async def selected_workers(session, monkeypatch):
    """Publish healthy policy before giving only one worker a broken local key."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    healthy, healthy_runner = worker(session, request, reference)
    await selected(session, healthy, request, reference)
    row = await prepared_job(session, healthy, request, reference)
    broken, broken_runner = worker(session, request, reference)
    error = RunnerPublicationConfigurationError(
        "runner publication configuration: unreadable /private/key.pem"
    )

    def missing_key(provider):
        """Simulate this actor's request-construction failure after policy selection."""
        raise error

    monkeypatch.setattr(broken_runner, "runner_image_request", missing_key)
    return healthy, healthy_runner, broken, broken_runner, row, error


@pytest.mark.parametrize("operation", ["prepare", "phase"])
@pytest.mark.parametrize("permanent_error", [None, "selected permanent failure"])
async def test_local_key_fault_preserves_selected_job(
    session, monkeypatch, selected_workers, operation, permanent_error
):
    """Queued and phase-boundary holds retain selected proof without provider cancel."""
    healthy, healthy_runner, broken, broken_runner, row, _ = selected_workers
    row.runner_image_error = permanent_error
    started = datetime.now(UTC) - timedelta(minutes=4)
    row.runner_image_started_at = started
    proof = (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    )
    cancel = AsyncMock(
        return_value=RunHandle(job_id=row.job_id, status=RunStatus.RUNNING)
    )
    monkeypatch.setattr(broken, "_runner_cancel", cancel)
    if operation == "phase":
        row.status = RunStatus.RUNNING
        row.external_ref = batch_handle_json(row.job_id)

        async def boundary(*_, session=None):
            """Invoke the production phase callback through a fake status response."""
            await prepare_before_launch()
            return RunHandle(job_id=row.job_id, status=RunStatus.RUNNING)

        monkeypatch.setattr(broken, "_runner_status", boundary)
        assert (await broken.poll(session, row)).status is RunStatus.RUNNING
    else:
        assert await broken._check_runner_image(session, row) == HOLD_RETRY
    assert row.status is (
        RunStatus.RUNNING if operation == "phase" else RunStatus.PENDING
    )
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    ) == proof
    assert row.runner_image_error == permanent_error
    assert row.runner_image_started_at == started
    assert row.wait_reason == "runner_image"
    assert (
        row.last_error == "Preparing runner image: waiting for selected worker policy"
    )
    assert not broken_runner.inspections and not broken_runner.submissions
    cancel.assert_not_awaited()
    assert await healthy._current_runner_requests(session) == {"gcpbatch": proof[0]}
    if permanent_error is None:
        assert await healthy._prepare_runner_image(session, row) is None
        assert healthy_runner.inspections == [proof[2]]
        assert (
            row.runner_image_run_id == proof[1] and row.runner_image_digest == proof[2]
        )
        assert row.runner_image_started_at is None
    else:
        with pytest.raises(RunnerPreparationFailed, match=permanent_error):
            await healthy._prepare_runner_image(session, row)
        assert row.runner_image_error == permanent_error


@pytest.mark.parametrize("operation", ["prepare", "launch"])
@pytest.mark.parametrize("missing_policy", [False, True])
@pytest.mark.parametrize("minutes", [44, 46])
async def test_local_key_hold_keeps_original_policy_deadline(
    session, selected_workers, operation, missing_policy, minutes
):
    """A local key fault uses the same finite hold even without a selected pool."""
    _, _, broken, broken_runner, row, _ = selected_workers
    if missing_policy:
        await session.execute(
            sa.delete(RunnerPreparationPolicy).where(
                RunnerPreparationPolicy.deployment == broken.deployment
            )
        )
    started = datetime.now(UTC) - timedelta(minutes=minutes)
    row.runner_image_started_at = started
    row.runner_image_error = "selected permanent failure"
    proof = (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    )
    if minutes == 46:
        with pytest.raises(RunnerPreparationFailed, match="selected.*45 minutes"):
            if operation == "prepare":
                await broken._prepare_runner_image(session, row)
            else:
                await broken._prepared_launch_runner(row, session)
    elif operation == "prepare":
        assert await broken._prepare_runner_image(session, row) == HOLD_RETRY
    else:
        with pytest.raises(RunnerPreparationPending, match="selected"):
            await broken._prepared_launch_runner(row, session)
    assert row.runner_image_started_at == started
    assert row.runner_image_error == "selected permanent failure"
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    ) == proof
    assert not broken_runner.inspections and not broken_runner.submissions


@pytest.mark.parametrize("attempt", [1, 3])
@pytest.mark.parametrize("permanent_error", [None, "selected permanent failure"])
async def test_local_key_fault_defers_final_launch_and_refunds_attempt(
    session, monkeypatch, selected_workers, attempt, permanent_error
):
    """First and last unstarted launch attempts defer without losing selected proof."""
    healthy, healthy_runner, broken, broken_runner, row, error = selected_workers
    row.harbor_job_config = {"agents": [{"name": "nop"}]}
    row.status = RunStatus.RUNNING
    row.attempts = attempt
    row.max_attempts = 3
    row.runner_image_error = permanent_error
    started = datetime.now(UTC) - timedelta(minutes=4)
    row.runner_image_started_at = started
    proof = (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    )
    monkeypatch.setattr(broken, "_capture_log_redaction_context", AsyncMock())
    monkeypatch.setattr(broken, "_placement_observer", lambda *_: None)
    await session.commit()
    await broken.claim_and_launch(session, claimed_job=row, run_id="owner")
    await session.commit()
    await session.refresh(row)
    assert row.status is RunStatus.PENDING
    assert row.attempts == attempt - 1
    assert row.external_ref is None and not broken_runner.submissions
    assert row.workflow_run_id == "owner" and row.wait_reason == "runner_image"
    assert (
        row.runner_image_workflow_id,
        row.runner_image_run_id,
        row.runner_image_digest,
    ) == proof
    assert row.runner_image_error == permanent_error
    assert row.runner_image_started_at == started
    assert row.failure_reason is None and row.failure_retryable is None
    assert "selected" in row.last_error and "/private/key.pem" not in row.last_error
    with pytest.raises(RunnerPreparationPending, match="selected") as pending:
        await broken._prepared_launch_runner(row, session)
    assert pending.value.__cause__ is error
    if permanent_error is None:
        assert await healthy._prepare_runner_image(session, row) is None
        assert row.runner_image_started_at is None
        await healthy._prepared_launch_runner(row, session)
        assert healthy_runner.inspections == [proof[2], proof[2]]
    else:
        with pytest.raises(RunnerPreparationFailed, match=permanent_error):
            await healthy._prepared_launch_runner(row, session)
