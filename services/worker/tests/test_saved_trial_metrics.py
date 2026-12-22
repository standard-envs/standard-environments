"""Finished trials' trace metrics are saved by the workflow's last step."""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_core.ports.runner import RunStatus
from ge_worker import service
from ge_worker.service import JobService


def _service(trial_ids):
    """A worker whose session lists *trial_ids* as the job's finished trials."""
    session = AsyncMock()
    session.scalars.return_value = trial_ids
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    worker = SimpleNamespace(
        _sessionmaker=factory,
        _services=SimpleNamespace(storage=object(), secrets=object()),
        _lane_output_storage=object(),
    )
    return worker, session


async def test_harbor_run_saves_each_finished_trial(monkeypatch):
    """Every finished trial of a run is saved with the worker's storage."""
    ids = [uuid4(), uuid4()]
    worker, session = _service(ids)
    save = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(service, "save_trial_metrics", save)
    monkeypatch.setattr(service, "save_trial_records", record)
    await JobService._save_trial_copies(worker, uuid4())
    stores = {
        "storage": worker._services.storage,
        "lane_output_storage": worker._lane_output_storage,
    }
    masked = {**stores, "secrets": worker._services.secrets}
    for saver, kwargs in ((save, stores), (record, masked)):
        assert [call.args[1] for call in saver.await_args_list] == ids
        assert saver.await_args_list[0].kwargs == kwargs


async def test_failed_save_is_logged_and_the_next_trial_still_saves(
    monkeypatch, caplog
):
    """A failed save leaves the first viewer to extract it and never fails the job."""
    ids = [uuid4(), uuid4()]
    worker, session = _service(ids)
    save = AsyncMock(side_effect=[RuntimeError("storage down"), None])
    record = AsyncMock()
    monkeypatch.setattr(service, "save_trial_metrics", save)
    monkeypatch.setattr(service, "save_trial_records", record)
    with caplog.at_level(logging.ERROR):
        await JobService._save_trial_copies(worker, uuid4())
    assert save.await_count == 2
    # The failed trial's metrics cost it nothing else: its records still save.
    assert record.await_count == 2
    session.rollback.assert_awaited_once()
    assert f"could not save trace metrics for {ids[0]}" in caplog.text


async def test_only_harbor_runs_are_queried():
    """Only harbor runs carry agent traces to save."""
    worker, session = _service([])
    await JobService._save_trial_copies(worker, uuid4())
    statement = session.scalars.await_args.args[0]
    assert "job_submissions.kind" in str(statement)
    assert HARBOR_RUN_KIND in statement.compile().params.values()


def _terminal_worker(order, outcome_status):
    """A worker whose session logs commits and whose step ends at *outcome_status*."""
    session = AsyncMock()
    session.commit.side_effect = lambda: order.append("commit")
    # A still-running poll rereads the row; finding none ends the look.
    session.execute.return_value = MagicMock(one_or_none=MagicMock(return_value=None))

    @asynccontextmanager
    async def owned(job_id, run_id):
        """Yield the logging session as the step's owned session."""
        yield session

    outcome = SimpleNamespace(status=outcome_status)
    row = SimpleNamespace(
        status=RunStatus.RUNNING,
        terminal_status=RunStatus.SUCCEEDED,
        cancel_requested_at=datetime.now(UTC),
        workflow_run_id="run",
        external_ref="ref",
        output_dir=None,
        started_at=None,
        job_id=uuid4(),
        wait_reason=None,
        cancellation_started_at=None,
        # Not holding a runner image: cancel still reads these columns.
        runner_image_workflow_id=None,
        runner_image_digest=None,
        runner_image_held_at=None,
        runner_image_retry_at=None,
        due_at=None,
        # An agent run regrades no trial.
        retry_of_trial_id=None,
        # Never held for a VM slot, so finishing it wakes no held row.
        placement_held_at=None,
    )
    # A poll looks at a row Harbor has not yet reported finished.
    session.get.return_value = SimpleNamespace(
        **{**vars(row), "terminal_status": None, "cancel_requested_at": None}
    )
    worker = SimpleNamespace(
        _owned_session=owned,
        _relock_owned=AsyncMock(return_value=row),
        _finish_terminal=AsyncMock(return_value=outcome),
        _finish_cancellation=AsyncMock(return_value=outcome),
        _end_job_role_routes=AsyncMock(),
        _revoke_job_role_routes=AsyncMock(),
        poll=AsyncMock(return_value=outcome),
        _retire_live_if_terminal=lambda job, result: None,
        _save_trial_copies=AsyncMock(side_effect=lambda job_id: order.append("save")),
        # Finish prepares human reviews after the save.
        prepare_human_reviews=AsyncMock(return_value=0),
    )
    # The poll step's real look, which the public step wraps.
    worker._poll_once = partial(JobService._poll_once, worker)
    return worker


@pytest.mark.parametrize("step", ["terminalize", "cancel", "poll_once"])
async def test_terminal_steps_leave_the_save_to_finish(monkeypatch, step):
    """No terminal step waits on extraction, so the workflow reaches finish at once."""
    order: list[str] = []
    worker = _terminal_worker(order, RunStatus.SUCCEEDED)
    monkeypatch.setattr(service, "_terminal_handle_from_row", lambda row, handle: row)
    await getattr(JobService, step)(worker, uuid4(), "run")
    assert "save" not in order


async def test_finish_saves_metrics_after_its_own_commits():
    """The last workflow step saves once route release and retries are durable."""
    order: list[str] = []
    worker = _terminal_worker(order, RunStatus.SUCCEEDED)
    worker._release_gateway_route = AsyncMock()
    worker._ask_for_job_routes = AsyncMock()
    await JobService.finish(worker, uuid4(), "run")
    assert order == ["commit", "commit", "save"]
