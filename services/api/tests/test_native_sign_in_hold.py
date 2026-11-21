"""A sign-in a running native-auth job holds is rotated only by that job (ADR-0008)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_credentials import (  # noqa: F401 -- secret_store is an autouse fixture
    _codex_credential,
    _codex_jwt,
    _stored_task,
    secret_store,
)

from ge_api.db.tables import JobCredential, JobSubmission
from ge_api.testing import as_user
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialRole
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.ports.runner import RunStatus


def _provider(calls: list[str], *, exp: int) -> httpx.AsyncClient:
    """The Codex token endpoint, recording each refresh it is asked for."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the call and return a rotated token that lasts until *exp*."""
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "access_token": _codex_jwt(exp),
                "refresh_token": "rt-new",
                "id_token": "id-new",
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


async def _conversion(
    session: AsyncSession, credential, status: RunStatus = RunStatus.RUNNING
) -> JobSubmission:
    """A Skill2Env conversion in *status* whose agent role is bound to *credential*."""
    job = JobSubmission(
        submitted_by=credential.user_id,
        kind=GENERATION_KIND,
        environment="gcpbatch",
        status=status,
        harbor_job_config={},
        credentials=[
            JobCredential(
                role=CredentialRole.AGENT, credential_id=credential.credential_id
            )
        ],
        max_attempts=1,
        attempts=1,
    )
    session.add(job)
    await session.flush()
    return job


@pytest.mark.parametrize(
    ("status", "rotated"),
    [
        (RunStatus.RUNNING, False),
        (RunStatus.SUCCEEDED, True),
        (RunStatus.PENDING, True),
    ],
)
async def test_submit_leaves_a_sign_in_a_running_conversion_holds(
    session: AsyncSession,
    secret_store: LocalFileSecretStore,  # noqa: F811
    users: dict[str, str],
    status: RunStatus,
    rotated: bool,
) -> None:
    """A due sign-in a running conversion holds is not refreshed at submit; once the
    conversion ends, or before it starts, submit refreshes it as before."""
    from ge_api.services.credentials import preflight_refresh

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 900
    )
    await _conversion(session, credential, status)
    before = credential.secret_ref
    calls: list[str] = []
    async with _provider(calls, exp=now + 10 * 86_400) as http:
        refreshed = await preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[credential.credential_id],
            http=http,
        )

    assert len(calls) == int(rotated)
    assert refreshed == ([credential.credential_id] if rotated else [])
    assert (credential.secret_ref != before) is rotated


async def test_a_job_naming_an_expired_held_sign_in_is_refused_with_the_holder(
    client: httpx.AsyncClient,
    session: AsyncSession,
    secret_store: LocalFileSecretStore,  # noqa: F811
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Submit refuses an expired sign-in a running conversion holds, as launch does,
    and names that conversion; the provider is never asked to rotate it."""
    from ge_api.routers import jobs as jobs_router
    from ge_api.services.credentials import CredentialPreflight

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now - 3600
    )
    holder = await _conversion(session, credential)
    task = await _stored_task(session, users)
    calls: list[str] = []
    async with _provider(calls, exp=now + 10 * 86_400) as http:

        class WithTokenEndpoint(CredentialPreflight):
            """Use the recording token endpoint for this submission."""

            def __init__(self, *args, **kwargs) -> None:
                """Supply the test transport to the normal preflight."""
                super().__init__(*args, **(kwargs | {"http": http}))

        monkeypatch.setattr(jobs_router, "CredentialPreflight", WithTokenEndpoint)
        response = await client.post(
            "/jobs",
            json={
                "task_id": str(task.task_id),
                "agents": ["codex"],
                "credential_id": str(credential.credential_id),
            },
            headers=as_user(users["contributor"]),
        )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "is expired" in detail
    assert f"Skill2Env job {holder.job_id}" in detail
    assert calls == []


async def test_refresh_on_use_leaves_a_held_sign_in_unrotated(
    session: AsyncSession,
    secret_store: LocalFileSecretStore,  # noqa: F811
    users: dict[str, str],
) -> None:
    """The plugin card, usage reads, model listing and Task QA refresh through this
    call; for a held sign-in it rotates nothing, so each uses the stored token."""
    from ge_api.services.credentials import (
        preflight_lead,
        refresh_subscription_credential_if_due,
    )

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 900
    )
    await _conversion(session, credential)
    before = credential.secret_ref
    calls: list[str] = []
    async with _provider(calls, exp=now + 10 * 86_400) as http:
        refreshed = await refresh_subscription_credential_if_due(
            session,
            secret_store,
            credential_id=credential.credential_id,
            user_id=users["contributor"],
            within=preflight_lead(credential),
            http=http,
        )

    assert refreshed is None
    assert calls == []
    assert credential.secret_ref == before


async def test_a_usage_read_shows_a_held_sign_in_without_rotating_it(
    client: httpx.AsyncClient,
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A usage click on an expired sign-in a running conversion holds reads with the
    stored token and never spends its single-use refresh token."""
    seen: list[str] = []
    calls: list[str] = []

    async def read(provider, kind, secret, *, http, stated=None):
        """Record the secret the allowance read received, without a provider call."""
        del provider, kind, http, stated
        seen.append(secret)
        from ge_core.credentials.usage import UsageRead, UsageStatus

        return UsageRead(UsageStatus.OK, "")

    async def allow(provider, kind, secret, store) -> None:
        """Accept the stored material; registration's catalog probe is not this read."""
        del provider, kind, secret, store

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", allow)
    monkeypatch.setattr("ge_api.services.credential_usage.read_usage", read)
    monkeypatch.setattr(
        "ge_api.routers.settings.usage_http_client",
        lambda: _provider(calls, exp=int(datetime.now(UTC).timestamp()) + 86_400),
    )
    owner = as_user(users["contributor"])
    secret = json.dumps(
        {
            "tokens": {
                "access_token": _codex_jwt(1),
                "refresh_token": "rt_held_not_for_the_wire",
                "account_id": "acct-held",
            },
            "auth_mode": "chatgpt",
        }
    )
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "oauth_subscription",
            "label": "held_codex",
            "secret": secret,
        },
        headers=owner,
    )
    assert created.status_code == 201, created.text
    from ge_api.db.tables import UserCredential

    credential = await session.get(
        UserCredential, UUID(created.json()["credential_id"])
    )
    await _conversion(session, credential)

    response = await client.post("/settings/credentials/usage", headers=owner)

    assert response.status_code == 200, response.text
    assert calls == []
    assert seen == [secret]


@pytest.mark.parametrize("refresher", ["refresh_on_use", "job_launch"])
async def test_holds_are_read_under_the_sign_in_refresh_lock(
    session: AsyncSession,
    engine,
    secret_store: LocalFileSecretStore,  # noqa: F811
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    refresher: str,
) -> None:
    """Each refresher reads holds while it has the sign-in's refresh lock, which every
    launch takes too, so no holder starts unseen between that read and a rotation."""
    import sqlalchemy as sa

    from ge_api.services import credentials as service

    now = int(datetime.now(UTC).timestamp())
    # A launch takes the lock even for a sign-in it does not rotate.
    exp = now + 900 if refresher == "refresh_on_use" else now + 10 * 86_400
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=exp
    )
    real = service.native_holds
    locked: list[bool] = []

    async def observed(session, credential_ids, **kwargs):
        """Ask a second connection whether each sign-in's refresh lock is taken."""
        async with engine.connect() as other:
            for credential_id in credential_ids:
                free = await other.scalar(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))"
                    ),
                    {"k": service.refresh_lock_key(credential_id)},
                )
                locked.append(not free)
        return await real(session, credential_ids, **kwargs)

    monkeypatch.setattr(service, "native_holds", observed)
    calls: list[str] = []
    async with _provider(calls, exp=now + 10 * 86_400) as http:
        if refresher == "refresh_on_use":
            await service.refresh_subscription_credential_if_due(
                session,
                secret_store,
                credential_id=credential.credential_id,
                user_id=users["contributor"],
                within=service.preflight_lead(credential),
                http=http,
            )
        else:
            await service.refresh_due_sign_ins(
                session,
                secret_store,
                {credential.credential_id: users["contributor"]},
                http=http,
            )

    assert locked == [True]


async def test_a_held_due_sign_in_skips_before_the_refresh_slot(
    session: AsyncSession,
    secret_store: LocalFileSecretStore,  # noqa: F811
    users: dict[str, str],
) -> None:
    """Submit leaves a held sign-in before it takes the engine's one refresh slot, so a
    refresh in flight for another submission does not refuse it as busy."""
    from sqlalchemy.ext.asyncio import AsyncConnection

    from ge_api.services import credentials as service

    now = int(datetime.now(UTC).timestamp())
    credential = await _codex_credential(
        session, secret_store, user_id=users["contributor"], exp=now + 900
    )
    await _conversion(session, credential)
    bind = session.bind
    assert isinstance(bind, AsyncConnection)
    service._PREFLIGHT_REFRESH_ADMITTED.add(bind.engine)
    try:
        refreshed = await service.preflight_refresh(
            session,
            secret_store,
            user_id=users["contributor"],
            credential_ids=[credential.credential_id],
        )
    finally:
        service._PREFLIGHT_REFRESH_ADMITTED.discard(bind.engine)

    assert refreshed == []
