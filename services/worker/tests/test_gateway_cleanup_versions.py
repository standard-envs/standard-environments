"""PostgreSQL witnesses for durable gateway cleanup version selection."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_job_submission import (
    _judge_route_row,
    _own_key_job,
    _own_key_service,
)

from ge_api.db.tables import (
    GatewayLoginModel,
    JobLogRedactionContext,
    JobSubmission,
)
from ge_api.services.job_log_redaction import record_job_log_redaction_context
from ge_core.ports.gateway_cleanup import CleanupRequest, CleanupVersion
from ge_core.ports.gateway_route import GatewayRoute
from ge_core.ports.runner import RunStatus


def _job_version(job: JobSubmission, gateway_id: str) -> CleanupVersion:
    """Name a job route's current key without carrying its token or secret ref."""
    token_id = job.gateway_route.token_id if job.gateway_route is not None else None
    return CleanupVersion(
        kind="job",
        row_id=str(job.job_id),
        gateway_id=gateway_id,
        token_fingerprint=(
            hashlib.sha256(token_id.encode()).hexdigest() if token_id else None
        ),
    )


async def test_cleanup_reports_all_four_real_versions_and_keeps_keys_before_entries(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A refused pass names job, route, login and context versions in cleanup order."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "version-identities"
    )
    moment = datetime.now(UTC)
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.SUCCEEDED
    job.deployment = service.deployment
    job.gateway_route.token_id = "cleanup-job-token-v1"
    session.add(job)
    await session.flush()

    route = _judge_route_row(lifecycle, job, credential)
    route.token_id = "cleanup-route-token-v1"
    route.ended_at = moment
    session.add(route)

    alias = "cleanup-version-entry"
    login = GatewayLoginModel(
        deployment_alias=alias,
        gateway_id=lifecycle.gateway_id,
        credential_id=credential.credential_id,
        upstream_model="openai/gpt-4.1-nano",
        api_base="https://api.cheaperinference.com/v1",
        credential_secret_ref="credential-version-before-rotation",
        input_cost_per_token=0.000001,
        output_cost_per_token=0.000005,
        registered_at=moment - timedelta(minutes=1),
    )
    session.add(login)
    context = await record_job_log_redaction_context(
        session,
        service._services.secrets,
        job.job_id,
        ["cleanup-context-material"],
    )
    context.invalidated_at = moment
    await session.commit()

    events: list[tuple[str, object]] = []

    async def refuse_release(route_value: GatewayRoute) -> None:
        """Record and refuse each provider key release."""
        events.append(("key", route_value.job_id))
        raise OSError("gateway unavailable")

    async def refuse_entry(alias_value: str) -> None:
        """Record and refuse the model entry deletion."""
        events.append(("entry", alias_value))
        raise OSError("gateway unavailable")

    async def refuse_context(secret_ref: str) -> None:
        """Record and refuse the secret-store deletion."""
        events.append(("context", secret_ref))
        raise OSError("secret store unavailable")

    monkeypatch.setattr(lifecycle, "release", refuse_release)
    monkeypatch.setattr(lifecycle, "forget_login_model", refuse_entry)
    monkeypatch.setattr(service._services.secrets, "delete", refuse_context)

    result = await service.run_gateway_cleanup(CleanupRequest())

    expected = {
        _job_version(job, lifecycle.gateway_id),
        CleanupVersion(
            kind="route",
            row_id=str(route.route_id),
            gateway_id=lifecycle.gateway_id,
            token_fingerprint=hashlib.sha256(b"cleanup-route-token-v1").hexdigest(),
            generation_at=route.minted_at,
        ),
        CleanupVersion(
            kind="login",
            row_id=alias,
            gateway_id=lifecycle.gateway_id,
            generation_at=login.registered_at,
        ),
        CleanupVersion(kind="context", row_id=str(context.context_id)),
    }
    assert set(result.refused) == expected
    assert result.retained == []
    assert result.completed == 0
    event_kinds = [kind for kind, _value in events]
    assert event_kinds.count("key") == 2
    key_positions = [index for index, kind in enumerate(event_kinds) if kind == "key"]
    assert max(key_positions) < event_kinds.index("entry")
    assert event_kinds.index("entry") < event_kinds.index("context")

    events.clear()
    monkeypatch.setattr(
        service._services.settings, "deployment_name", "other-deployment"
    )
    shared = await service.run_gateway_cleanup(CleanupRequest())

    assert set(shared.refused) == expected - {_job_version(job, lifecycle.gateway_id)}
    assert [value for kind, value in events if kind == "key"] == [route.route_id]


async def test_asks_keep_old_versions_held_filter_to_due_and_clear_replacements(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Asks process new work while old versions wait, and due passes fence rotations."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "version-replacement"
    )
    moment = datetime.now(UTC)
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.SUCCEEDED
    job.deployment = service.deployment
    job.gateway_route.token_id = "replacement-job-token-v1"
    session.add(job)
    await session.flush()

    route = _judge_route_row(lifecycle, job, credential)
    route.token_id = "replacement-route-token-v1"
    route.ended_at = moment
    session.add(route)
    alias = "replacement-login-entry"
    login = GatewayLoginModel(
        deployment_alias=alias,
        gateway_id=lifecycle.gateway_id,
        credential_id=credential.credential_id,
        upstream_model="openai/gpt-4.1-nano",
        api_base="https://api.cheaperinference.com/v1",
        credential_secret_ref="credential-version-before-reregistration",
        input_cost_per_token=0.000001,
        output_cost_per_token=0.000005,
        registered_at=moment - timedelta(minutes=1),
    )
    session.add(login)
    context = await record_job_log_redaction_context(
        session,
        service._services.secrets,
        job.job_id,
        ["replacement-context-material"],
    )
    context.invalidated_at = moment

    other_job = _own_key_job(lifecycle, credential)
    other_job.status = RunStatus.SUCCEEDED
    other_job.deployment = "another-deployment"
    other_job.gateway_route.token_id = "foreign-deployment-token"
    session.add(other_job)
    await session.commit()

    released: list[GatewayRoute] = []
    login_calls: list[str] = []
    failed_job_ids = {job.job_id, route.route_id}

    async def release(route_value: GatewayRoute) -> None:
        """Record releases and refuse the selected generations."""
        released.append(route_value)
        if route_value.job_id in failed_job_ids:
            raise OSError("gateway unavailable")

    async def refuse_entry(alias_value: str) -> None:
        """Keep the original login generation pending until it is replaced."""
        login_calls.append(alias_value)
        raise OSError(f"gateway entry {alias_value} unavailable")

    async def delete_secret(_secret_ref: str) -> None:
        """Keep the original context pending for its due retry."""
        raise OSError("secret store unavailable")

    monkeypatch.setattr(lifecycle, "release", release)
    monkeypatch.setattr(lifecycle, "forget_login_model", refuse_entry)
    monkeypatch.setattr(service._services.secrets, "delete", delete_secret)

    first = await service.run_gateway_cleanup(CleanupRequest())
    old_versions = set(first.refused)
    old_job = _job_version(job, lifecycle.gateway_id)
    old_route = CleanupVersion(
        kind="route",
        row_id=str(route.route_id),
        gateway_id=lifecycle.gateway_id,
        token_fingerprint=hashlib.sha256(b"replacement-route-token-v1").hexdigest(),
        generation_at=route.minted_at,
    )
    old_login = CleanupVersion(
        kind="login",
        row_id=alias,
        gateway_id=lifecycle.gateway_id,
        generation_at=login.registered_at,
    )
    old_context = CleanupVersion(kind="context", row_id=str(context.context_id))
    assert old_versions == {old_job, old_route, old_login, old_context}
    assert login_calls == [alias]
    assert all(route_value.job_id != other_job.job_id for route_value in released)

    clean_new_job = _own_key_job(lifecycle, credential)
    clean_new_job.status = RunStatus.SUCCEEDED
    clean_new_job.deployment = service.deployment
    clean_new_job.gateway_route.token_id = "new-work-token"
    session.add(clean_new_job)
    alias_only_job = _own_key_job(lifecycle, credential)
    alias_only_job.status = RunStatus.SUCCEEDED
    alias_only_job.deployment = service.deployment
    alias_only_job.gateway_route.token_id = None
    session.add(alias_only_job)
    failed_job_ids.add(alias_only_job.job_id)
    await session.commit()

    second = await service.run_gateway_cleanup(
        CleanupRequest(held=list(first.refused), due=[], include_new=True)
    )
    alias_only_version = _job_version(alias_only_job, lifecycle.gateway_id)
    assert second.refused == [alias_only_version]
    assert set(second.retained) == old_versions
    assert second.completed == 1
    assert {route_value.job_id for route_value in released} == {
        job.job_id,
        route.route_id,
        clean_new_job.job_id,
        alias_only_job.job_id,
    }

    job.gateway_route.token_id = "replacement-job-token-v2"
    route.token_id = "replacement-route-token-v2"
    route.minted_at = moment + timedelta(seconds=1)
    login.registered_at = moment + timedelta(seconds=1)
    login.credential_secret_ref = credential.secret_ref
    await session.commit()

    replacement = await service.run_gateway_cleanup(
        CleanupRequest(
            held=[*first.refused, alias_only_version], due=[], include_new=True
        )
    )
    replacement_job = _job_version(job, lifecycle.gateway_id)
    replacement_route = CleanupVersion(
        kind="route",
        row_id=str(route.route_id),
        gateway_id=lifecycle.gateway_id,
        token_fingerprint=hashlib.sha256(b"replacement-route-token-v2").hexdigest(),
        generation_at=route.minted_at,
    )
    assert set(replacement.refused) == {replacement_job, replacement_route}
    assert set(replacement.retained) == {old_context, alias_only_version}
    assert [route_value.token_id for route_value in released[-2:]] == [
        "replacement-job-token-v2",
        "replacement-route-token-v2",
    ]
    assert login_calls == [alias]

    async def delete_secret(_secret_ref: str) -> None:
        """Allow the due redaction context to be purged."""

    monkeypatch.setattr(service._services.secrets, "delete", delete_secret)
    new_judge = _judge_route_row(lifecycle, clean_new_job, credential)
    session.add(new_judge)
    await session.commit()

    before_due = len(released)
    due = await service.run_gateway_cleanup(
        CleanupRequest(
            held=[*first.refused, *replacement.refused, alias_only_version],
            due=[old_job, old_route, old_login, old_context],
            include_new=False,
        )
    )
    assert due.refused == []
    assert due.completed == 1
    assert set(due.retained) == {
        replacement_job,
        replacement_route,
        alias_only_version,
    }
    assert len(released) == before_due
    assert login_calls == [alias]
    await session.refresh(new_judge)
    assert new_judge.ended_at is None

    before_alias_retry = len(released)
    alias_retry = await service.run_gateway_cleanup(
        CleanupRequest(
            held=[alias_only_version],
            due=[alias_only_version],
            include_new=False,
        )
    )
    assert alias_retry.refused == [alias_only_version]
    assert alias_retry.retained == []
    assert len(released) == before_alias_retry + 1
    assert released[-1].job_id == alias_only_job.job_id
    assert released[-1].token_id is None

    await service.run_gateway_cleanup(
        CleanupRequest(held=[*due.retained], include_new=True)
    )
    await session.refresh(new_judge)
    assert new_judge.released_at is not None


@pytest.mark.parametrize(
    ("holder", "already_released"),
    [("job", False), ("judge", False), ("job", True)],
)
async def test_a_due_key_release_cleans_only_the_entry_it_unblocks(
    session, users, bundle_storage, tmp_path, monkeypatch, holder, already_released
) -> None:
    """After the last key releases, remove its stale entry in the same deadline pass."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, f"due-entry-{holder}"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.SUCCEEDED
    job.deployment = service.deployment
    job.gateway_route.token_id = "cleanup-held-key"
    alias = "held-login-entry"
    job.gateway_route.deployment_alias = alias
    session.add(job)
    await session.flush()
    if holder == "judge":
        job.gateway_route.released_at = datetime.now(UTC)
        judge = _judge_route_row(lifecycle, job, credential)
        judge.deployment_alias = alias
        judge.token_id = "cleanup-held-judge-key"
        judge.ended_at = datetime.now(UTC)
        session.add(judge)

    def stale_entry(name: str) -> GatewayLoginModel:
        """Name an entry which still carries the login's replaced secret reference."""
        return GatewayLoginModel(
            deployment_alias=name,
            gateway_id=lifecycle.gateway_id,
            credential_id=credential.credential_id,
            upstream_model="openai/gpt-4.1-nano",
            api_base="https://api.cheaperinference.com/v1",
            credential_secret_ref="old-credential-ref",
            input_cost_per_token=1e-6,
            output_cost_per_token=5e-6,
            registered_at=datetime.now(UTC),
        )

    entry = stale_entry(alias)
    session.add(entry)
    await session.commit()

    async def refuse(_route: GatewayRoute) -> None:
        """Keep the last key live during the initial pass."""
        raise OSError("the gateway refused the key release")

    release = lifecycle.release
    monkeypatch.setattr(lifecycle, "release", refuse)
    initial = await service.run_gateway_cleanup(CleanupRequest())
    assert len(initial.refused) == 1
    assert lifecycle.forgotten == []

    unrelated = stale_entry("unrelated-login-entry")
    session.add(unrelated)
    monkeypatch.setattr(lifecycle, "release", release)
    if already_released:
        assert await service._release_gateway_route(job)
    await session.commit()
    retry = await service.run_gateway_cleanup(
        CleanupRequest(held=initial.refused, due=initial.refused, include_new=False)
    )

    assert lifecycle.forgotten == [alias]
    assert retry.completed == (1 if already_released else 2)
    assert retry.refused == retry.retained == []
    await session.refresh(entry)
    await session.refresh(unrelated)
    assert entry.removed_at is not None
    assert unrelated.removed_at is None


async def test_a_due_locked_context_is_retained_without_deleting_its_secret(
    session, users, bundle_storage, tmp_path, engine, monkeypatch
) -> None:
    """A skip-locked context stays held and reaches the secret store after unlock."""
    lifecycle, service, _credential = await _own_key_service(
        session, bundle_storage, tmp_path, "locked-cleanup-context"
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    service._sessionmaker = factory
    job_id = uuid4()
    context_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    context = JobLogRedactionContext(
        context_id=context_id,
        job_id=job_id,
        secret_ref="recorded-context-ref",
        invalidated_at=datetime.now(UTC),
    )
    async with factory() as seed:
        seed.add(job)
        await seed.flush()
        seed.add(context)
        await seed.commit()

    deleted: list[str] = []

    async def delete_secret(secret_ref: str) -> None:
        """Record an external secret deletion requested by the cleanup pass."""
        deleted.append(secret_ref)

    monkeypatch.setattr(service._services.secrets, "delete", delete_secret)
    version = CleanupVersion(kind="context", row_id=str(context_id))
    lock_session = factory()
    try:
        try:
            locked = await lock_session.scalar(
                sa.select(JobLogRedactionContext)
                .where(JobLogRedactionContext.context_id == context_id)
                .with_for_update()
            )
            assert locked is not None
            held = await service.run_gateway_cleanup(
                CleanupRequest(held=[version], due=[version], include_new=False)
            )
            assert held.retained == [version]
            assert held.refused == []
            assert held.completed == 0
            assert deleted == []
        finally:
            await lock_session.rollback()
            await lock_session.close()

        released = await service.run_gateway_cleanup(
            CleanupRequest(held=[version], due=[version], include_new=False)
        )
        assert released.retained == []
        assert released.refused == []
        assert released.completed == 1
        assert deleted == ["recorded-context-ref"]
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(JobLogRedactionContext).where(
                    JobLogRedactionContext.context_id == context_id
                )
            )
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.commit()
