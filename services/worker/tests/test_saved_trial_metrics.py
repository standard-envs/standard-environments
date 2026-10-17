"""Finished trials' trace metrics are saved before cleanup, best effort."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from ge_api.services.run_visibility import HARBOR_RUN_KIND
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
        _services=SimpleNamespace(storage=object()),
        _lane_output_storage=object(),
    )
    return worker, session


async def test_harbor_run_saves_each_finished_trial(monkeypatch):
    """Every finished trial of a run is saved with the worker's storage."""
    ids = [uuid4(), uuid4()]
    worker, session = _service(ids)
    save = AsyncMock()
    monkeypatch.setattr(service, "save_trial_metrics", save)
    await JobService._save_trial_metrics(
        worker, SimpleNamespace(kind=HARBOR_RUN_KIND, job_id=uuid4())
    )
    assert [call.args[1] for call in save.await_args_list] == ids
    assert save.await_args_list[0].kwargs == {
        "storage": worker._services.storage,
        "lane_output_storage": worker._lane_output_storage,
    }


async def test_failed_save_is_logged_and_the_next_trial_still_saves(
    monkeypatch, caplog
):
    """A failed save leaves the first viewer to extract it and never fails the job."""
    ids = [uuid4(), uuid4()]
    worker, session = _service(ids)
    save = AsyncMock(side_effect=[RuntimeError("storage down"), None])
    monkeypatch.setattr(service, "save_trial_metrics", save)
    with caplog.at_level(logging.ERROR):
        await JobService._save_trial_metrics(
            worker, SimpleNamespace(kind=HARBOR_RUN_KIND, job_id=uuid4())
        )
    assert save.await_count == 2
    session.rollback.assert_awaited_once()
    assert str(ids[0]) in caplog.text


async def test_other_job_kinds_save_nothing(monkeypatch):
    """Only harbor runs carry agent traces to save."""
    worker, _ = _service([uuid4()])
    save = AsyncMock()
    monkeypatch.setattr(service, "save_trial_metrics", save)
    await JobService._save_trial_metrics(
        worker, SimpleNamespace(kind="gate", job_id=uuid4())
    )
    save.assert_not_awaited()
