"""Exact per-capture inputs survive original credential deletion and secret GC."""

import json
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobLogRedactionContext, JobSubmission
from ge_api.services.credentials import collect_orphaned_secrets
from ge_api.services.job_log_redaction import (
    JobLogRedactionMissing,
    JobLogRedactionUnavailable,
    JobLogRedactionUncertified,
    load_job_log_redaction_materials,
    purge_revoked_job_log_contexts,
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
    # Only a blob the vault no longer holds is told apart: no retry brings it back.
    assert isinstance(exc.value, JobLogRedactionMissing) is (corrupt_payload is None)


async def test_gc_keeps_captures_until_job_deletion(
    session, context_job, context_store
):
    context = await record_job_log_redaction_context(
        session, context_store, context_job.job_id, ["captured-secret"]
    )
    orphan = await context_store.put("unreferenced-secret")
    removed = await collect_orphaned_secrets(session, context_store)
    assert removed == [orphan]
    assert await load_job_log_redaction_materials(
        session, context_store, context_job.job_id
    ) == ["captured-secret"]

    await session.delete(context_job)
    await session.flush()
    removed = await collect_orphaned_secrets(session, context_store)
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

    removed = await collect_orphaned_secrets(session, context_store)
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


async def test_revocation_purges_associated_copies_but_preserves_unrelated_context(
    session, context_job, context_store, users
):
    from ge_api.services.credentials import register_credential, revoke_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider

    first = await register_credential(
        session,
        context_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="revoked",
        secret="sk-revoked-context-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="test",
    )
    other = await register_credential(
        session,
        context_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="kept",
        secret="sk-unrelated-context-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="test",
    )
    purged = await record_job_log_redaction_context(
        session,
        context_store,
        context_job.job_id,
        [await context_store.get(first.secret_ref)],
        credential_ids=[first.credential_id],
    )
    kept = await record_job_log_redaction_context(
        session,
        context_store,
        context_job.job_id,
        [await context_store.get(other.secret_ref)],
        credential_ids=[other.credential_id],
    )

    await revoke_credential(
        session,
        context_store,
        credential_id=first.credential_id,
        user_id=users["contributor"],
    )

    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )
    assert await purge_revoked_job_log_contexts(session, context_store) == 1
    with pytest.raises(SecretNotFound):
        await context_store.get(purged.secret_ref)
    assert await context_store.get(kept.secret_ref)
    assert purged.invalidated_at is not None
    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )
    with pytest.raises(JobLogRedactionUnavailable):
        await record_job_log_redaction_context(
            session,
            context_store,
            context_job.job_id,
            ["stale-material"],
            credential_ids=[first.credential_id],
        )


async def test_capture_and_revocation_serialize_without_resurrecting_material(
    isolated_engine, tmp_path
):
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.services.credentials import register_credential, revoke_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.models.user import Role

    entered = asyncio.Event()
    release = asyncio.Event()
    revoking = asyncio.Event()

    class BlockingStore(LocalFileSecretStore):
        block = False

        async def put(self, secret):
            if self.block:
                entered.set()
                await release.wait()
            return await super().put(secret)

    secrets = BlockingStore(tmp_path / "serialized-secrets")
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    user_id = "context-race-owner"
    material = "sk-race-context-A9x_Kd3Qw8Ex2mQw8Ex2m"
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.flush()
        credential = await register_credential(
            setup,
            secrets,
            user_id=user_id,
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            label="race",
            secret=material,
            salt="race",
        )
        job = JobSubmission(job_id=uuid4(), submitted_by=user_id, harbor_job_config={})
        setup.add(job)
        await setup.commit()
    secrets.block = True

    async def capture():
        async with factory() as writer:
            context = await record_job_log_redaction_context(
                writer,
                secrets,
                job.job_id,
                [material],
                credential_ids=[credential.credential_id],
            )
            await writer.commit()
            return context.secret_ref

    async def revoke():
        async with factory() as writer:
            revoking.set()
            await revoke_credential(
                writer, secrets, credential_id=credential.credential_id, user_id=user_id
            )
            await writer.commit()

    capture_task = asyncio.create_task(capture())
    revoke_task = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        revoke_task = asyncio.create_task(revoke())
        await asyncio.wait_for(revoking.wait(), timeout=5)
        assert not revoke_task.done()
        release.set()
        ref = await asyncio.wait_for(capture_task, timeout=5)
        await asyncio.wait_for(revoke_task, timeout=5)
    finally:
        release.set()
        await asyncio.gather(
            capture_task,
            *([revoke_task] if revoke_task else []),
            return_exceptions=True,
        )
    async with factory() as cleaner:
        assert await purge_revoked_job_log_contexts(cleaner, secrets) == 1
        await cleaner.commit()
    with pytest.raises(SecretNotFound):
        await secrets.get(ref)
    async with factory() as reader:
        with pytest.raises(JobLogRedactionUncertified):
            await load_job_log_redaction_materials(reader, secrets, job.job_id)
        with pytest.raises(JobLogRedactionUnavailable):
            await record_job_log_redaction_context(
                reader,
                secrets,
                job.job_id,
                [material],
                credential_ids=[credential.credential_id],
            )


async def test_account_erasure_preserves_invalid_context_until_bounded_purge(
    session, context_job, context_store, users
):
    from ge_api.db.tables import JobLogRedactionCredential, User
    from ge_api.services.credentials import register_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider

    credential = await register_credential(
        session,
        context_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="erased",
        secret="sk-erased-context-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="erase",
    )
    context = await record_job_log_redaction_context(
        session,
        context_store,
        context_job.job_id,
        [await context_store.get(credential.secret_ref)],
        credential_ids=[credential.credential_id],
    )

    await session.execute(sa.delete(User).where(User.user_id == users["contributor"]))

    assert (
        await session.scalar(sa.select(JobLogRedactionCredential.credential_id)) is None
    )
    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(
            session, context_store, context_job.job_id
        )
    assert await purge_revoked_job_log_contexts(session, context_store) == 1
    with pytest.raises(SecretNotFound):
        await context_store.get(context.secret_ref)


async def test_bounded_purge_retries_without_starving_newer_contexts(
    session, context_job, tmp_path
):
    from datetime import UTC, datetime

    class FailingStore(LocalFileSecretStore):
        blocked = None
        calls = []

        async def delete(self, ref):
            self.calls.append(ref)
            if ref == self.blocked:
                raise OSError("do not retain this secret-bearing error")
            await super().delete(ref)

    secrets = FailingStore(tmp_path / "retry-purge")
    contexts = [
        await record_job_log_redaction_context(
            session, secrets, context_job.job_id, [str(i)]
        )
        for i in range(3)
    ]
    for context in contexts:
        context.invalidated_at = datetime.now(UTC)
    await session.flush()
    contexts.sort(key=lambda context: context.context_id)
    secrets.blocked = contexts[0].secret_ref
    assert await purge_revoked_job_log_contexts(session, secrets, limit=1) == 0
    assert len(secrets.calls) == 1
    assert await purge_revoked_job_log_contexts(session, secrets, limit=1) == 1
    assert len(secrets.calls) == 2
    assert contexts[1].purged_at is not None
    secrets.blocked = None
    savepoint = await session.begin_nested()
    assert await purge_revoked_job_log_contexts(session, secrets, limit=2) == 2
    await savepoint.rollback()
    assert await purge_revoked_job_log_contexts(session, secrets, limit=2) == 2


async def test_purge_skips_more_refused_contexts_than_one_query_can_bind(
    session, tmp_path
):
    """Refused contexts are skipped through one array bind, so a pass past asyncpg's
    32767 binds still reads its next page."""
    secrets = LocalFileSecretStore(tmp_path / "bind-purge")
    refused = [uuid4() for _ in range(33_000)]

    assert await purge_revoked_job_log_contexts(session, secrets, refused=refused) == 0
