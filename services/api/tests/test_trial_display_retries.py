"""Display retries retain source generations and truthful failure states."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_trial_artifacts_api import RUNNER, _run, _task

from ge_api.db.tables import DisplayProjectionJob, JobSubmission, TrialDisplayProjection
from ge_api.services import display_preparation, trial_artifacts, trial_display
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.scrubber import Scrubber


@pytest.mark.parametrize(
    "field", ["artifacts_digest", "finished_at", "harbor_payload", "output_dir"]
)
async def test_source_trigger_requeues_all_scopes_after_mid_publish_change(
    session, users, tmp_path, monkeypatch, field
):
    """Every hashed source field invalidates committed scopes and retains a retry."""
    task = await _task(session, name="source-scopes", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    initial_request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    assert initial_request is not None
    initial_generation = initial_request.generation
    job = await session.get(JobSubmission, trial.job_id)
    step_path = "steps/step-1/agent/trajectory.json"
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    monkeypatch.setattr(
        trial_display,
        "locate_trial_artifacts",
        AsyncMock(return_value=SimpleNamespace(aclose=AsyncMock())),
    )
    monkeypatch.setattr(
        trial_artifacts,
        "list_artifacts",
        lambda resolved: [SimpleNamespace(name=step_path, kind="agent-trajectory")],
    )
    monkeypatch.setattr(
        trial_display,
        "extract_playback",
        lambda *args: trial_display.playback_chunks({"steps": []}, Scrubber()),
    )
    extracted = 0

    async def extract_then_change(callback):
        """Change the real source after one scope has already been committed."""
        nonlocal extracted
        result = callback()
        if isinstance(callback, partial):
            extracted += 1
            if extracted == 2:
                if field == "output_dir":
                    job.output_dir += "-changed"
                elif field == "finished_at":
                    trial.finished_at += timedelta(seconds=1)
                elif field == "harbor_payload":
                    trial.harbor_payload = {"changed": True}
                else:
                    trial.artifacts_digest = "sha256:" + "a" * 64
                await session.flush()
        return result

    monkeypatch.setattr(trial_display, "run_in_projection_slot", extract_then_change)

    @asynccontextmanager
    async def factory():
        """Keep durable consumer commits inside the fixture's outer transaction."""
        yield session

    assert await display_preparation.prepare_one_display(factory, object(), object())
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    assert request is not None and request.generation == initial_generation + 1
    assert request.attempts == 0 and request.lease_id is None
    # Non-purge source updates keep committed rows intact and mark them pending
    # so Zero stops serving stale revisions while replacement runs.
    prior_rows = list(
        await session.scalars(
            sa.select(TrialDisplayProjection).where(
                TrialDisplayProjection.trial_id == trial_id
            )
        )
    )
    assert prior_rows and all(row.state == "pending" for row in prior_rows)
    assert await display_preparation.prepare_one_display(factory, object(), object())
    rows = list(
        await session.scalars(
            sa.select(TrialDisplayProjection).where(
                TrialDisplayProjection.trial_id == trial_id
            )
        )
    )
    assert {row.artifact_path for row in rows} == {
        trial_display.DEFAULT_ARTIFACT,
        "agent/root-trajectory.json",
        step_path,
    }
    assert all(row.state == "ready" for row in rows)
    assert (
        await session.scalar(
            sa.select(DisplayProjectionJob).where(
                DisplayProjectionJob.trial_id == trial_id
            )
        )
        is None
    )


async def test_retry_during_final_failure_lease_keeps_failure_visible(
    client, session, users, tmp_path
):
    """An unaccepted retry cannot replace the last failed attempt with pending."""
    task = await _task(session, name="leased-retry", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    before_generation = request.generation
    request.attempts = display_preparation.MAX_ATTEMPTS
    request.lease_id = uuid4()
    request.available_at = datetime.now(UTC) + timedelta(seconds=300)
    await display_preparation._record_failure(session, None, trial_id)
    await session.commit()

    url = f"/trials/{trial_id}/display"
    response = await client.post(url + "/retry", headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "failed"
    assert response.json()["reason"] == "preparation_failed"
    await session.refresh(request)
    assert request.lease_id is not None
    assert request.attempts == display_preparation.MAX_ATTEMPTS
    assert (await client.get(url, headers=as_user(RUNNER))).json()["state"] == "failed"
    failed_step = await client.get(
        url,
        params={"artifact_path": "steps/step-absent/agent/trajectory.json"},
        headers=as_user(RUNNER),
    )
    assert failed_step.json()["state"] == "failed"
    assert failed_step.json()["reason"] == "preparation_failed"

    request.lease_id = None
    request.error = "preparation_failed"
    await session.commit()
    response = await client.post(url + "/retry", headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "pending"
    await session.refresh(request)
    assert request.attempts == 0 and request.error is None
    assert request.generation == before_generation + 1


async def test_missing_scope_stays_pending_until_preparation_finishes(
    client, session, users, tmp_path, monkeypatch
):
    """A committed root cannot label a not-yet-published step as absent."""
    task = await _task(session, name="pending-scope", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    step_path = "steps/step-1/agent/trajectory.json"
    monkeypatch.setattr(
        trial_display,
        "locate_trial_artifacts",
        AsyncMock(return_value=SimpleNamespace(aclose=AsyncMock())),
    )
    monkeypatch.setattr(
        trial_artifacts,
        "list_artifacts",
        lambda resolved: [SimpleNamespace(name=step_path, kind="agent-trajectory")],
    )
    monkeypatch.setattr(
        trial_display,
        "extract_playback",
        lambda *args: trial_display.playback_chunks({"steps": []}, Scrubber()),
    )
    states = []

    async def inspect_before_extract(callback):
        """Read the step after the combined root commits and before it publishes."""
        if isinstance(callback, partial) and callback.args[1] == step_path:
            response = await client.get(
                f"/trials/{trial_id}/display",
                params={"artifact_path": step_path},
                headers=as_user(RUNNER),
            )
            assert response.status_code == 200, response.text
            states.append(response.json()["state"])
        return callback()

    monkeypatch.setattr(trial_display, "run_in_projection_slot", inspect_before_extract)

    @asynccontextmanager
    async def factory():
        """Keep preparation inside the fixture transaction."""
        yield session

    assert await display_preparation.prepare_one_display(factory, object(), object())
    assert states == ["pending"]
    response = await client.get(
        f"/trials/{trial_id}/display",
        params={"artifact_path": step_path},
        headers=as_user(RUNNER),
    )
    assert response.json()["state"] == "ready"
    response = await client.get(
        f"/trials/{trial_id}/display",
        params={"artifact_path": "steps/step-absent/agent/trajectory.json"},
        headers=as_user(RUNNER),
    )
    assert response.json()["state"] == "unavailable"
    assert response.json()["reason"] == "artifact_absent"
