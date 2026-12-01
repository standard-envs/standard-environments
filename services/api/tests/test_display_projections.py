"""Prepared displays preserve large steps and authorize every bounded hot read."""

from __future__ import annotations

import json
import re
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


@pytest.mark.parametrize("field", ["scrub_version", "projector_version"])
async def test_a_display_prepared_under_earlier_rules_is_prepared_again(
    client, session, users, tmp_path, monkeypatch, field
):
    """A projection stamped with an earlier scrub or projector rule is withheld."""
    task = await _task(session, name="old-scrub", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    root = Path(trial.trial_uri.removeprefix("file://"))
    step = {"step_id": 0, "source": "agent", "message": "message 0"}
    document = {"schema_version": "ATIF-v1.7", "agent": {"name": "a"}, "steps": [step]}
    (root / "agent/trajectory.json").write_text(json.dumps(document))
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    await trial_display.save_trial_display(session, trial.trial_id, object())
    url = f"/trials/{trial.trial_id}/display"
    assert (await client.get(url, headers=as_user(RUNNER))).json()["state"] == "ready"

    rows = await session.scalars(
        sa.select(TrialDisplayProjection).where(
            TrialDisplayProjection.trial_id == trial.trial_id
        )
    )
    for row in rows:
        setattr(row, field, 1)
    await session.flush()
    stale = await client.get(url, headers=as_user(RUNNER))
    assert stale.json()["state"] == "pending" and stale.json()["metadata"] is None


def test_the_synced_display_query_reads_the_current_scrub_version():
    """Zero's trial display query names the same scrub version the API stamps, so the
    synced read never serves a projection the REST read withholds."""
    queries = Path(__file__).parents[2] / "zero" / "src" / "queries.ts"
    text = queries.read_text()
    wheres = re.findall(r"where\('scrubVersion', (\d+)\)", text)
    assert wheres == [str(trial_display.SCRUB_VERSION)]
    projectors = re.findall(r"trialDisplay.*?where\('projectorVersion', (\d+)\)", text)
    assert projectors == [str(trial_display.PROJECTOR_VERSION)]
    assert "trialDisplay.where('state', 'ready')" in text


async def test_trial_display_releases_its_connection_before_waiting_for_a_slot(
    session, users, tmp_path, monkeypatch
):
    """No transaction stays open while preparation queues for a projection slot."""
    task = await _task(session, name="slot-release", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    root = Path(trial.trial_uri.removeprefix("file://"))
    document = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "antigravity-cli"},
        "steps": [{"step_id": 0, "source": "agent", "message": "message 0"}],
    }
    (root / "agent/trajectory.json").write_text(json.dumps(document))
    await session.flush()
    order: list[str] = []
    monkeypatch.setattr(
        session, "close", AsyncMock(side_effect=lambda: order.append("close"))
    )
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    real_slot = trial_display.run_in_projection_slot

    async def slot(work):
        """Note each wait for a projection slot, then run the work."""
        order.append("slot")
        return await real_slot(work)

    monkeypatch.setattr(trial_display, "run_in_projection_slot", slot)
    await trial_display.save_trial_display(session, trial.trial_id, object())

    assert order[:2] == ["close", "slot"], order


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
    from ge_core.ports.runner import RunStatus

    task = await _task(session, name="queue-trial", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task, status=RunStatus.RUNNING)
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
    before_request = await session.scalar(
        sa.select(DisplayProjectionJob).where(
            DisplayProjectionJob.trial_id == trial.trial_id
        )
    )
    assert before_request is not None
    before_generation = before_request.generation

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
    assert request is not None and request.generation == before_generation + 1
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


async def test_trial_backfill_requeues_an_old_projector_version(
    session, users, tmp_path, monkeypatch
):
    """The trial backfill notices a ready row stamped with the old projector."""
    from ge_api.services.display_preparation import backfill_display_jobs

    task = await _task(
        session, name="old-projector-backfill", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    await trial_display.save_trial_display(session, trial.trial_id, object())
    row = await session.get(
        TrialDisplayProjection, (trial.trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert row is not None
    row.projector_version = 1
    await session.execute(
        sa.delete(DisplayProjectionJob).where(
            DisplayProjectionJob.trial_id == trial.trial_id
        )
    )
    await session.commit()
    count, _ = await backfill_display_jobs(session, kind="trial", limit=100)
    assert count >= 1
    assert (
        await session.scalar(
            sa.select(DisplayProjectionJob).where(
                DisplayProjectionJob.trial_id == trial.trial_id
            )
        )
        is not None
    )


async def test_scrub_context_change_keeps_inflight_revision(
    session, users, tmp_path, monkeypatch
):
    """STA-115: redaction-context rows no longer invalidate or block preparation."""
    from uuid import uuid4

    from ge_api.db.tables import JobLogRedactionContext

    task = await _task(
        session, name="scrub-generation", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id, job_id = trial.trial_id, trial.job_id
    await session.flush()
    before_request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    assert before_request is not None
    before_generation = before_request.generation
    monkeypatch.setattr(session, "close", AsyncMock())

    async def changed_scrubber(*args, **kwargs):
        """Add an invalidated capture row during prep without blocking publication."""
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
    row = await session.get(
        TrialDisplayProjection, (trial_id, trial_display.DEFAULT_ARTIFACT)
    )
    assert row is not None and row.state == "ready"
    request = await session.scalar(
        sa.select(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    assert request is not None and request.generation == before_generation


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


@pytest.mark.parametrize("limit", ["bytes", "chunks"])
def test_playback_refuses_aggregate_limits_without_partial_content(monkeypatch, limit):
    """Many small steps cannot bypass either prepared playback bound."""
    from ge_core.storage_stream import TooLarge

    document = {"steps": [{"message": "x" * 32} for _ in range(4)]}
    if limit == "bytes":
        monkeypatch.setattr(trial_display, "MAX_PLAYBACK_BYTES", 100, raising=False)
    else:
        monkeypatch.setattr(trial_display, "MAX_PLAYBACK_CHUNKS", 3, raising=False)
    with pytest.raises(TooLarge):
        trial_display.playback_chunks(document, Scrubber())


def test_playback_checks_source_size_before_scrubbing(monkeypatch):
    """A refused large document never creates a full scrubbed copy."""
    from ge_core.storage_stream import TooLarge

    monkeypatch.setattr(trial_display, "MAX_PLAYBACK_BYTES", 32, raising=False)

    def no_scrub(value):
        """The source limit is checked before the scrubber sees any content."""
        raise AssertionError("oversized display was scrubbed")

    with pytest.raises(TooLarge):
        trial_display.playback_chunks({"steps": [{"message": "x" * 64}]}, no_scrub)


def test_native_prepared_source_limit_precedes_fold(tmp_path, monkeypatch):
    """Prepared playback refuses a large native transcript before parsing it."""
    from ge_api.services import trial_artifacts
    from ge_core.storage_stream import TooLarge

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "codex.txt").write_text("x" * 64)
    monkeypatch.setattr(trial_artifacts, "projection_eligible", lambda name: True)
    monkeypatch.setattr(trial_artifacts, "agent_log_name", lambda name: "codex.txt")
    monkeypatch.setattr(
        trial_artifacts, "incremental_projector_for", lambda name: object()
    )

    def no_fold(*args, **kwargs):
        """The bounded source must be refused before any native fold work."""
        raise AssertionError("oversized native source was folded")

    monkeypatch.setattr(trial_artifacts, "_single_agent_step_trajectory", no_fold)
    with pytest.raises(TooLarge):
        trial_artifacts.read_single_step_transcript_source(
            tmp_path, "codex", max_bytes=32
        )


async def test_prepared_trial_limit_is_explicit_and_keeps_originals(
    session, users, tmp_path, monkeypatch
):
    """Aggregate trial storage refuses a complete scope and retains raw evidence."""
    task = await _task(
        session, name="bounded-display", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    root = Path(trial.trial_uri.removeprefix("file://"))
    trajectory = root / "agent/trajectory.json"
    original = json.dumps({"steps": [{"message": "x" * 100}]})
    trajectory.write_text(original)
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(trial_display, "MAX_TRIAL_BYTES", 200, raising=False)
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    await trial_display.save_trial_display(session, trial.trial_id, object())
    rows = list(
        await session.scalars(
            sa.select(TrialDisplayProjection).where(
                TrialDisplayProjection.trial_id == trial.trial_id
            )
        )
    )
    assert sum(row.total_bytes for row in rows) <= 200
    root_row = next(
        row for row in rows if row.artifact_path == "agent/root-trajectory.json"
    )
    assert root_row.state == "unavailable" and root_row.reason == "display_limit"
    assert root_row.chunk_count == 0
    assert trajectory.read_text() == original


async def test_shared_display_purge_deletes_only_the_selected_job(
    session, users, tmp_path, monkeypatch
):
    """Both purge services share deletion of all display scopes and queued work."""
    from ge_api.services.display_purge import delete_job_displays

    task = await _task(session, name="display-purge", visibility=TaskVisibility.PRIVATE)
    trials = [
        await _run(session, tmp_path / str(index), task=task) for index in range(2)
    ]
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    for trial in trials:
        trajectory = (
            Path(trial.trial_uri.removeprefix("file://")) / "agent/trajectory.json"
        )
        trajectory.write_text(
            json.dumps({"steps": [{"source": "agent", "message": "retained"}]})
        )
        trial.finished_at = datetime.now(UTC)
        await session.flush()
        await trial_display.save_trial_display(session, trial.trial_id, object())
    await delete_job_displays(session, trials[0].job_id)
    await session.flush()
    for table in (TrialDisplayProjection, TrialDisplayChunk, DisplayProjectionJob):
        assert not list(
            await session.scalars(
                sa.select(table).where(table.trial_id == trials[0].trial_id)
            )
        )
        assert list(
            await session.scalars(
                sa.select(table).where(table.trial_id == trials[1].trial_id)
            )
        )
    assert Path(trials[0].trial_uri.removeprefix("file://")).is_dir()


@pytest.mark.parametrize("value", ["\n\t\x00界😀", {1: [True, None, 3.5]}, {}])
def test_display_size_matches_compact_json(value):
    """The bounded counter counts escapes, Unicode and JSON keys exactly."""
    from ge_api.services.display_limits import bounded_json_size

    assert bounded_json_size(value, 1000) == len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def test_prepared_sealed_source_limit_precedes_read(tmp_path, monkeypatch):
    """A large retained ATIF file is refused before loading its payload."""
    from uuid import uuid4

    from ge_api.services import trial_artifacts
    from ge_core.storage_stream import TooLarge

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "trajectory.json").write_text("x" * 64)
    monkeypatch.setattr(trial_display, "MAX_PLAYBACK_BYTES", 32)

    def no_read(*args, **kwargs):
        """The prepared source budget is enforced before reading the file."""
        raise AssertionError("oversized sealed source was read")

    monkeypatch.setattr(trial_artifacts._LocalFile, "read_exact", no_read)
    resolved = trial_artifacts.ResolvedTrialArtifacts(
        uuid4(), tmp_path, tmp_path, "codex"
    )
    with pytest.raises(TooLarge):
        trial_display.extract_playback(
            resolved, trial_display.DEFAULT_ARTIFACT, Scrubber()
        )


def test_prepared_native_fold_enforces_encoded_result_limit(tmp_path, monkeypatch):
    """A small native source cannot expand past the prepared fold's byte budget."""
    from types import SimpleNamespace

    from ge_api.services import trial_artifacts
    from ge_core.storage_stream import TooLarge

    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "codex.txt").write_text("line\n")
    monkeypatch.setattr(trial_artifacts, "projection_eligible", lambda name: True)
    monkeypatch.setattr(trial_artifacts, "agent_log_name", lambda name: "codex.txt")
    projector = SimpleNamespace(
        feed=lambda *args, **kwargs: SimpleNamespace(steps=[{"message": "x" * 128}])
    )
    monkeypatch.setattr(
        trial_artifacts, "incremental_projector_for", lambda name: projector
    )
    monkeypatch.setattr(
        trial_artifacts, "_single_agent_step_trajectory", lambda *args, **kwargs: {}
    )
    with pytest.raises(TooLarge):
        trial_artifacts.read_single_step_transcript_source(
            tmp_path, "codex", max_bytes=64
        )
