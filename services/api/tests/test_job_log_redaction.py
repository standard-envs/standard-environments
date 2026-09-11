"""Exact per-capture inputs survive original credential deletion and secret GC."""

import json
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobLogRedactionContext, JobSubmission
from ge_api.services.credentials import collect_orphaned_secrets
from ge_api.services.job_log_redaction import (
    JobLogRedactionUnavailable,
    JobLogRedactionUncertified,
    load_job_log_redaction_materials,
    record_job_log_redaction_context,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound


@pytest.fixture
async def context_job(session, users):
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by=users["contributor"],
        status=RunStatus.RUNNING,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    return job


@pytest.fixture
def context_store(tmp_path):
    return LocalFileSecretStore(tmp_path / "redaction-secrets")


async def test_capture_preserves_deleted_originals_and_every_attempt(
    session, context_job, context_store
):
    first_token, second_token = (
        "opaque-token-before-refresh",
        "opaque-token-after-refresh",
    )
    original = await context_store.put(first_token)
    first = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, [await context_store.get(original)]
    )
    await context_store.delete(original)
    second = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, [second_token]
    )

    assert first.context_id != second.context_id
    assert first.secret_ref != second.secret_ref
    assert json.loads(await context_store.get(first.secret_ref)) == [first_token]
    assert await load_job_log_redaction_materials(
        session, context_store, context_job.job_id
    ) == sorted([first_token, second_token])
    assert first_token not in first.secret_ref


async def test_empty_capture_is_distinct_from_historical_job(
    session, context_job, context_store
):
    assert (
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )
        is None
    )
    await record_job_log_redaction_context(
        session, context_store, context_job.job_id, []
    )
    assert (
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )
        == []
    )


@pytest.mark.parametrize("corrupt_payload", [None, '{"token":"do-not-echo"}', "[2]"])
async def test_missing_or_corrupt_capture_never_returns_partial_context(
    session, context_job, context_store, corrupt_payload
):
    await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["known-material"]
    )
    broken = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["do-not-echo"]
    )
    if corrupt_payload is None:
        await context_store.delete(broken.secret_ref)
    else:
        await context_store.put_at(broken.secret_ref, corrupt_payload)

    with pytest.raises(JobLogRedactionUnavailable) as exc:
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )
    assert "do-not-echo" not in str(exc.value)


async def test_gc_keeps_captures_until_job_deletion(
    session, context_job, context_store
):
    context = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["captured-secret"]
    )
    orphan = await context_store.put("unreferenced-secret")
    removed = await collect_orphaned_secrets(
        session, context_store, context_store._root
    )
    assert removed == [orphan]
    assert await load_job_log_redaction_materials(
        session, context_store, context_job.job_id
    ) == ["captured-secret"]

    await session.delete(context_job)
    await session.flush()
    removed = await collect_orphaned_secrets(
        session, context_store, context_store._root
    )
    assert removed == [context.secret_ref]
    with pytest.raises(SecretNotFound):
        await context_store.get(context.secret_ref)


async def test_rolled_back_capture_is_reclaimed_without_losing_previous_capture(
    session, context_job, context_store
):
    kept = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["retained-secret"]
    )
    savepoint = await session.begin_nested()
    rolled_back = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["rolled-back-secret"]
    )
    orphan_ref = rolled_back.secret_ref
    await savepoint.rollback()

    removed = await collect_orphaned_secrets(
        session, context_store, context_store._root
    )
    assert removed == [orphan_ref]
    assert await context_store.get(kept.secret_ref)
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(JobLogRedactionContext)
        )
        == 1
    )


async def test_oversized_capture_marks_all_job_diagnostics_unavailable(
    session, context_job, context_store
):
    from ge_api.services.job_log_redaction import MAX_CONTEXT_BYTES

    await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["previous-material"]
    )
    context = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["x" * MAX_CONTEXT_BYTES]
    )
    assert len((await context_store.get(context.secret_ref)).encode()) < 100
    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )


async def test_capture_count_overflow_marks_unavailable_without_unbounded_growth(
    session, context_job, context_store, monkeypatch
):
    from ge_api.services import job_log_redaction

    monkeypatch.setattr(job_log_redaction, "MAX_CONTEXTS", 2)
    for material in ["first", "second", "overflow", "still-overflow"]:
        await record_job_log_redaction_context(
            session, context_store, context_job.job_id, [material]
        )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(JobLogRedactionContext)
        )
        == 3
    )
    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )


async def test_aggregate_capture_size_is_a_diagnostic_limit(
    session, context_job, context_store, monkeypatch
):
    from ge_api.services import job_log_redaction

    monkeypatch.setattr(job_log_redaction, "MAX_JOB_CONTEXT_BYTES", 32)
    for material in ["a" * 16, "b" * 16]:
        await record_job_log_redaction_context(
            session, context_store, context_job.job_id, [material]
        )
    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )
