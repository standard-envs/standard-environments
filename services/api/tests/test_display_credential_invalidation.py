"""Credential rotations invalidate prepared reads without processing run history."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_trial_artifacts_api import RUNNER, _run, _task

from ge_api.db.tables import (
    DisplayProjectionJob,
    TrialDisplayProjection,
    UserCredential,
)
from ge_api.services import trial_display
from ge_api.services.display_scrub import DisplayScrubChanged
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.scrubber import Scrubber


def credential() -> UserCredential:
    """Production-shaped credential metadata with no stored secret; each call is a new
    live credential, so it takes its own label (`uq_user_credentials_live_label`)."""
    token = str(uuid4())
    return UserCredential(
        user_id=RUNNER,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label=f"rotation-{token[:8]}",
        secret_ref=token,
        fingerprint=token,
        hint="test",
    )


async def test_rotation_coalesces_history_and_lazily_prepares_requested_trial(
    session, users, tmp_path, monkeypatch
):
    """Each rotation leaves history alone and only requested stale trials enqueue."""
    task = await _task(
        session, name="credential-history", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fixed")),
    )
    await trial_display.save_trial_display(session, trial.trial_id, object())
    await session.execute(sa.delete(DisplayProjectionJob))
    session.add(credential())
    await session.flush()
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DisplayProjectionJob)
        )
        == 0
    )
    row = await session.get(
        TrialDisplayProjection, (trial.trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert row is not None
    owner = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    response = await trial_display.read_display(
        session, owner, trial.trial_id, trial_display.DEFAULT_ARTIFACT
    )
    assert response["state"] == "pending" and response["metadata"] is None
    chunks = await trial_display.read_chunks(
        session,
        owner,
        trial.trial_id,
        trial_display.DEFAULT_ARTIFACT,
        row.revision,
        0,
        10,
    )
    assert chunks["chunks"] == [] and chunks["state"] == "pending"
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DisplayProjectionJob)
        )
        == 1
    )
    session.add(credential())
    await session.flush()
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DisplayProjectionJob)
        )
        == 1
    )
    await trial_display.save_trial_display(session, trial.trial_id, object())
    response = await trial_display.read_display(
        session, owner, trial.trial_id, trial_display.DEFAULT_ARTIFACT
    )
    assert response["state"] == "ready"


async def test_rotation_during_preparation_refuses_old_scrub_material(
    session, users, tmp_path, monkeypatch
):
    """A rotation after scrub capture cannot publish a stale revision."""
    task = await _task(
        session, name="credential-inflight", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())

    async def rotate(*args, **kwargs):
        """Change the indexed owner epoch after preparation captured its value."""
        session.add(credential())
        await session.flush()
        return Scrubber(), "old-material"

    monkeypatch.setattr(trial_display, "credential_scrubber", rotate)
    with pytest.raises(OSError, match="display_scrub_generation_changed"):
        await trial_display.save_trial_display(session, trial.trial_id, object())
    assert (
        await session.get(
            TrialDisplayProjection, (trial.trial_id, trial_display.DEFAULT_ARTIFACT)
        )
        is None
    )


@pytest.mark.parametrize(
    "path", [trial_display.DEFAULT_ARTIFACT, "agent/root-trajectory.json"]
)
async def test_rotation_restarts_exhausted_scrub_once_without_poll_resets(
    session, users, tmp_path, monkeypatch, path
):
    """A new scrub epoch gets a fresh budget while current failures stay exhausted."""
    from ge_api.services.display_preparation import _record_failure

    task = await _task(
        session, name="credential-exhausted", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    trial_id = trial.trial_id
    await _record_failure(session, None, trial_id)
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    request.attempts = 5
    request.error = "preparation_failed"
    await session.flush()
    session.add(credential())
    await session.flush()
    owner = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    first = await trial_display.read_display(session, owner, trial_id, path)
    assert first["state"] == "pending"
    await session.refresh(request)
    assert request.attempts == 0
    request.attempts = 5
    await session.flush()
    await _record_failure(session, None, trial_id)
    await session.flush()
    second = await trial_display.read_display(session, owner, trial_id, path)
    await session.refresh(request)
    assert second["state"] == "failed" and request.attempts == 5


@pytest.mark.parametrize("failure", [DisplayScrubChanged, OSError, RuntimeError])
async def test_inflight_scrub_change_preserves_fresh_attempt_budget(
    session, users, tmp_path, monkeypatch, failure
):
    """A rotation on the last old attempt returns only that request to the queue."""
    from contextlib import asynccontextmanager

    from ge_api.services import display_preparation

    task = await _task(
        session, name="credential-worker", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    trial_id = trial.trial_id
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    request.attempts = 4
    await session.flush()

    @asynccontextmanager
    async def factory():
        """Keep claims and acknowledgments within the isolated test transaction."""
        yield session

    async def changed(*args, **kwargs):
        """Commit the independent credential mutation before discarding old work."""
        session.add(credential())
        await session.commit()
        raise failure("vault failed during credential rotation")

    monkeypatch.setattr(display_preparation, "save_trial_display", changed)
    assert await display_preparation.prepare_one_display(factory, object(), object())
    await session.refresh(request)
    assert request.attempts == 0 and request.lease_id is None
    assert (
        await session.get(
            TrialDisplayProjection, (trial_id, trial_display.DEFAULT_ARTIFACT)
        )
        is None
    )
