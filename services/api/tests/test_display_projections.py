"""Prepared displays preserve large steps and authorize every bounded hot read."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import (
    DisplayProjectionJob,
    JobSubmission,
    TaskDisplayProjection,
    TrialDisplayChunk,
    TrialDisplayProjection,
)
from ge_api.services import trial_display
from ge_api.services.bundles import ingest_bundle
from ge_api.services.task_workspace import read_task_workspace
from ge_api.testing import as_user, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.scrubber import Scrubber


def test_step_chunks_preserve_large_unicode_and_scrub_before_splitting():
    """Huge steps stay complete and a secret crossing the byte cap cannot leak."""
    secret = "opaque-secret-material"
    document = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "any-harness"},
        "extra": {"retained": True},
        "steps": [
            {
                "step_id": 1,
                "source": "agent",
                "message": "界" * 50000 + secret + "😀" * 50000,
            },
            {
                "step_id": 2,
                "source": "tool",
                "observation": {"results": [{"content": secret}]},
            },
        ],
    }
    metadata, chunks, total = trial_display.playback_chunks(
        document, Scrubber([secret])
    )
    assert metadata == {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "any-harness"},
        "extra": {"retained": True},
        "step_count": 2,
    }
    assert len(chunks) > 2
    assert all(
        len(row["content"].encode()) <= trial_display.CHUNK_BYTES for row in chunks
    )
    assert total == sum(len(row["content"].encode()) for row in chunks)
    restored = [
        json.loads(
            "".join(row["content"] for row in chunks if row["step_index"] == index)
        )
        for index in range(2)
    ]
    assert "界" * 50000 in restored[0]["message"]
    assert "😀" * 50000 in restored[0]["message"]
    assert secret not in json.dumps(restored)
    assert restored[1]["step_id"] == 2
    from ge_core.scrubber import scrub_structure

    assert {
        **{key: value for key, value in metadata.items() if key != "step_count"},
        "steps": restored,
    } == scrub_structure(document, Scrubber([secret]))
    assert [row["chunk_index"] for row in chunks] == list(range(len(chunks)))


async def test_prepared_trial_hot_pages_auth_revision_and_purge(
    client, session, users, tmp_path, monkeypatch
):
    """Hot reads avoid artifacts and withhold private or stale evidence."""
    task = await _task(
        session, name="prepared-private", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    root = Path(trial.trial_uri.removeprefix("file://"))
    document = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "antigravity-cli"},
        "steps": [
            {"step_id": index, "source": "agent", "message": f"message {index}"}
            for index in range(4)
        ],
    }
    (root / "agent/trajectory.json").write_text(json.dumps(document))
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    await trial_display.save_trial_display(session, trial.trial_id, object())

    async def no_artifacts(*args, **kwargs):
        """A prepared read never resolves the underlying object tree."""
        raise AssertionError("prepared read touched artifacts")

    monkeypatch.setattr(trial_display, "locate_trial_artifacts", no_artifacts)
    url = f"/trials/{trial.trial_id}/display"
    meta = await client.get(url, headers=as_user(RUNNER))
    assert meta.status_code == 200, meta.text
    data = meta.json()
    assert data["state"] == "ready" and data["metadata"]["step_count"] == 4
    assert "message" not in json.dumps(data)
    params = {"revision": data["revision"], "offset": 0, "limit": 2}
    first = await client.get(url + "/chunks", params=params, headers=as_user(RUNNER))
    assert first.status_code == 200, first.text
    assert [
        json.loads(row["content"])["step_id"] for row in first.json()["chunks"]
    ] == [0, 1]
    assert first.json()["next_offset"] == 2
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404
    assert (
        await client.get(url + "/chunks", params=params, headers=as_user(STRANGER))
    ).status_code == 404
    stale = await client.get(
        url + "/chunks", params={**params, "revision": "old"}, headers=as_user(RUNNER)
    )
    assert stale.json()["state"] == "pending" and stale.json()["chunks"] == []
    trial.harbor_payload = {"source_changed": True}
    await session.flush()
    pending = await client.get(url, headers=as_user(RUNNER))
    assert pending.json()["state"] == "pending" and pending.json()["metadata"] is None
    job = await session.get(JobSubmission, trial.job_id)
    job.purged_at = datetime.now(UTC)
    await session.flush()
    assert (await client.get(url, headers=as_user(RUNNER))).status_code == 404
    assert not list(
        await session.scalars(
            sa.select(TrialDisplayProjection).where(
                TrialDisplayProjection.trial_id == trial.trial_id
            )
        )
    )
    assert not list(
        await session.scalars(
            sa.select(TrialDisplayChunk).where(
                TrialDisplayChunk.trial_id == trial.trial_id
            )
        )
    )


async def test_task_hot_workspace_uses_prepared_content_and_fresh_visibility(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    """A prepared task opens without object I/O, while visibility is checked anew."""
    from ge_api.services import task_workspace
    from ge_api.services.authoring import AuthoringNotFound

    root = write_bundle(tmp_path / "prepared-task")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ingested.task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    first = await read_task_workspace(
        session, bundle_storage, owner, ingested.task.task_id
    )
    await session.flush()
    assert await session.get(TaskDisplayProjection, ingested.task.task_id) is not None

    async def no_storage(*args, **kwargs):
        """Warm workspace reads use the prepared immutable content."""
        raise AssertionError("hot workspace read storage")

    monkeypatch.setattr(task_workspace, "_produce_projection", no_storage)
    second = await read_task_workspace(
        session, bundle_storage, owner, ingested.task.task_id
    )
    assert (first.instruction, first.task_toml, first.criteria) == (
        second.instruction,
        second.task_toml,
        second.criteria,
    )
    with pytest.raises(AuthoringNotFound):
        await read_task_workspace(
            session,
            bundle_storage,
            Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR),
            ingested.task.task_id,
        )


async def test_database_enqueue_is_idempotent_and_tracks_terminal_source(
    session, users, tmp_path
):
    """Terminal ingestion enqueues durable work without duplicate requests."""
    task = await _task(session, name="queue-trial", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    assert (
        await session.scalar(
            sa.select(DisplayProjectionJob).where(
                DisplayProjectionJob.trial_id == trial.trial_id
            )
        )
        is None
    )
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(
            DisplayProjectionJob.trial_id == trial.trial_id
        )
    )
    assert request is not None
    old_generation = request.generation
    trial.harbor_payload = {"retained": True}
    await session.flush()
    await session.refresh(request)
    assert request.generation == old_generation + 1
    assert (
        len(
            list(
                await session.scalars(
                    sa.select(DisplayProjectionJob).where(
                        DisplayProjectionJob.trial_id == trial.trial_id
                    )
                )
            )
        )
        == 1
    )


async def test_queue_retries_fail_closed_and_acknowledges_recovery(
    session, users, tmp_path, monkeypatch
):
    """A scrubber outage withholds content until the same request recovers."""
    from contextlib import asynccontextmanager

    from ge_api.services import display_preparation

    task = await _task(session, name="queue-retry", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())

    @asynccontextmanager
    async def factory():
        """Use the fixture's savepoint for each durable consumer transaction."""
        yield session

    scrubber = AsyncMock(
        side_effect=[RuntimeError("vault unavailable"), (Scrubber(), "fp")]
    )
    monkeypatch.setattr(trial_display, "credential_scrubber", scrubber)
    assert await display_preparation.prepare_one_display(factory, object(), object())
    cached = await session.get(
        TrialDisplayProjection, (trial.trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert cached.state == "failed" and cached.metadata_document is None
    assert not list(
        await session.scalars(
            sa.select(TrialDisplayChunk).where(
                TrialDisplayChunk.trial_id == trial.trial_id
            )
        )
    )
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(
            DisplayProjectionJob.trial_id == trial.trial_id
        )
    )
    assert request.attempts == 1 and request.lease_id is None
    request.available_at = datetime.now(UTC)
    await session.flush()
    assert await display_preparation.prepare_one_display(factory, object(), object())
    trial_id = trial.trial_id
    session.expire_all()
    recovered = await session.get(
        TrialDisplayProjection, (trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert recovered.state == "ready"
    assert (
        await session.scalar(
            sa.select(DisplayProjectionJob).where(
                DisplayProjectionJob.trial_id == trial_id
            )
        )
        is None
    )


async def test_source_change_during_preparation_keeps_new_generation_queued(
    session, users, tmp_path, monkeypatch
):
    """A source update during a lease preserves the newer queue generation."""
    from contextlib import asynccontextmanager

    from ge_api.services import display_preparation

    task = await _task(
        session, name="queue-generation", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()

    @asynccontextmanager
    async def factory():
        """Keep each claim and acknowledgment under the fixture's savepoint."""
        yield session

    async def changed(*args, **kwargs):
        """Simulate a newer terminal ingest arriving while extraction runs."""
        trial.harbor_payload = {"new_generation": True}
        await session.flush()

    monkeypatch.setattr(display_preparation, "save_trial_display", changed)
    assert await display_preparation.prepare_one_display(factory, object(), object())
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(
            DisplayProjectionJob.trial_id == trial.trial_id
        )
    )
    assert request is not None and request.generation == 2
    assert request.attempts == 0 and request.lease_id is None


async def test_uuid_backfill_cursor_resumes_without_requeueing_current_task(
    session, users, tmp_path, bundle_storage
):
    """A persisted UUID cursor bounds scans and matching content stays reusable."""
    from ge_api.services.authoring_criteria import CriteriaProjection
    from ge_api.services.display_preparation import backfill_display_jobs
    from ge_api.services.task_display import store_task_display

    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(
        session,
        bundle_storage,
        owner,
        write_bundle(tmp_path / "backfill-task"),
        layered=True,
    )
    await session.execute(
        sa.delete(DisplayProjectionJob).where(
            DisplayProjectionJob.task_id == ingested.task.task_id
        )
    )
    await store_task_display(
        session,
        ingested.task,
        ("instruction", "[task]", CriteriaProjection("weighted_mean", ())),
    )
    count, cursor = await backfill_display_jobs(session, kind="task", limit=100)
    assert count >= 1 and cursor is not None
    assert (
        await session.scalar(
            sa.select(DisplayProjectionJob).where(
                DisplayProjectionJob.task_id == ingested.task.task_id
            )
        )
        is None
    )
    assert await backfill_display_jobs(
        session, kind="task", after=cursor, limit=100
    ) == (0, None)


async def test_scrub_context_change_blocks_inflight_revision(
    session, users, tmp_path, monkeypatch
):
    """Scrub-material updates prevent publication of an older in-flight revision."""
    from uuid import uuid4

    from ge_api.db.tables import JobLogRedactionContext

    task = await _task(
        session, name="scrub-generation", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id, job_id = trial.trial_id, trial.job_id
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())

    async def changed_scrubber(*args, **kwargs):
        """Invalidate scrub identity after preparation captures its generation."""
        session.add(
            JobLogRedactionContext(
                context_id=uuid4(),
                job_id=job_id,
                secret_ref="test-capture",
                invalidated_at=datetime.now(UTC),
            )
        )
        await session.flush()
        return Scrubber(), "old-fingerprint"

    monkeypatch.setattr(trial_display, "credential_scrubber", changed_scrubber)
    await trial_display.save_trial_display(session, trial_id, object())
    assert (
        await session.get(
            TrialDisplayProjection, (trial_id, trial_display.DEFAULT_ARTIFACT)
        )
        is None
    )
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    assert request.generation == 2


async def test_explicit_retry_restarts_exhausted_request_but_get_does_not(
    client, session, users, tmp_path, monkeypatch
):
    """Polling preserves exhausted retries until an authorized viewer requests Retry."""
    from ge_api.services.display_preparation import _record_failure

    task = await _task(
        session, name="retry-endpoint", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    await _record_failure(session, None, trial_id)
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    request.attempts = 5
    request.error = "preparation_failed"
    await session.flush()
    url = f"/trials/{trial_id}/display"
    response = await client.get(url, headers=as_user(RUNNER))
    assert response.json()["state"] == "failed"
    await session.refresh(request)
    assert request.attempts == 5
    assert (
        await client.post(url + "/retry", headers=as_user(STRANGER))
    ).status_code == 404
    response = await client.post(url + "/retry", headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "pending"
    await session.refresh(request)
    assert request.attempts == 0 and request.error is None


async def test_expired_final_lease_publishes_failure_without_sixth_read(
    session, users, tmp_path, monkeypatch
):
    """A process lost on its final attempt becomes failed after its lease expires."""
    from contextlib import asynccontextmanager
    from datetime import timedelta
    from uuid import uuid4

    from ge_api.services import display_preparation

    task = await _task(session, name="final-lease", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    request.attempts = display_preparation.MAX_ATTEMPTS
    request.lease_id = uuid4()
    request.error = None
    request.available_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.flush()

    @asynccontextmanager
    async def factory():
        """Keep claim and acknowledgment transactions inside the test savepoint."""
        yield session

    source_read = AsyncMock(side_effect=AssertionError("sixth source read"))
    monkeypatch.setattr(display_preparation, "save_trial_display", source_read)
    assert await display_preparation.prepare_one_display(factory, object(), object())
    source_read.assert_not_awaited()
    cached = await session.get(
        TrialDisplayProjection, (trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert cached.state == "failed" and cached.metadata_document is None
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    assert request.attempts == display_preparation.MAX_ATTEMPTS
    assert request.lease_id is None and request.error == "preparation_failed"
    assert not await display_preparation.prepare_one_display(
        factory, object(), object()
    )
