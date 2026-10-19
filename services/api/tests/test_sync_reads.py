"""Replica credentials and grants preserve the existing read authorization boundary."""

from dataclasses import replace
from uuid import uuid4

import jwt
import pytest
import sqlalchemy as sa
from pydantic import SecretStr

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    SyncAuthorizationEpoch,
    SyncReadGrant,
    Task,
    User,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import TOKEN_AUDIENCE, TOKEN_ISSUER
from ge_api.settings import ApiSettings
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility

KEY = "sync-read-test-key-that-is-at-least-32-bytes"


@pytest.fixture
async def sync_enabled(api_app, session):
    """Enable dedicated replica tokens with live database identity resolution."""
    api_app.state.api_settings = ApiSettings(
        zero_enabled=True, zero_signing_secret=SecretStr(KEY)
    )
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    original = api_app.state.services.identity

    class LiveIdentity:
        """Use fixture authentication but re-resolve background callers from SQL."""

        async def authenticate(self, headers):
            """Preserve ordinary test request identities."""
            return await original.authenticate(headers)

        async def principal_for(self, user_id):
            """Read changed roles and account tombstones in the current transaction."""
            return await DatabasePrincipalRepository.read_principal(session, user_id)

    api_app.state.services = replace(api_app.state.services, identity=LiveIdentity())


async def _token(client, user_id="dev-contributor"):
    """Mint the same dedicated token the browser receives."""
    response = await client.post("/sync/token", headers=as_user(user_id))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["token"]


async def test_zero_disabled_by_default(client, users):
    """An unconfigured deployment exposes no replica credential."""
    response = await client.post("/sync/token", headers=as_user("dev-contributor"))
    assert response.status_code == 503


async def test_token_has_only_scoped_identity(client, users, sync_enabled):
    """No original token, role snapshot, or provider credentials enter Zero."""
    token = await _token(client)
    claims = jwt.decode(
        token, KEY, algorithms=["HS256"], audience=TOKEN_AUDIENCE, issuer=TOKEN_ISSUER
    )
    assert set(claims) == {"sub", "aud", "iss", "iat", "exp", "jti"}
    assert claims["exp"] - claims["iat"] == 300
    rejected = await client.get("/tasks", headers={"authorization": f"Bearer {token}"})
    assert rejected.status_code == 401


async def test_grants_revoke_on_task_privacy_and_role_changes(
    client, session, users, sync_enabled
):
    """Existing replicated grants cease matching after privacy or role changes."""
    task = Task(
        org="sync-test",
        name="private",
        version=1,
        digest="sha256:" + "d" * 64,
        contributor_id="dev-contributor",
        title="Private",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    token = await _token(client, "dev-admin")
    headers = {"authorization": f"Bearer {token}"}
    request = {
        "resources": [
            {"kind": "task", "id": str(task.task_id)},
            {"kind": "task", "id": str(uuid4())},
        ]
    }
    response = await client.post("/sync/authorize", headers=headers, json=request)
    assert response.status_code == 200, response.text
    assert response.json()["allowed"] == [request["resources"][0]]
    epoch = response.json()["epoch"]
    await session.execute(
        sa.update(User).where(User.user_id == "dev-admin").values(role="contributor")
    )
    assert await session.scalar(sa.select(SyncAuthorizationEpoch.version)) > epoch
    response = await client.post("/sync/authorize", headers=headers, json=request)
    assert response.json()["allowed"] == []
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(SyncReadGrant)) == 0
    )


async def test_empty_revalidation_checks_live_account(
    client, session, users, sync_enabled
):
    """Empty query retransforms still reject a deactivated account."""
    token = await _token(client)
    headers = {"authorization": f"Bearer {token}"}
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 200
    await session.execute(
        sa.update(User).where(User.user_id == "dev-contributor").values(is_active=False)
    )
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 401


async def test_bad_expired_and_wrong_audience_tokens_are_rejected(
    client, users, sync_enabled
):
    """Only valid, unexpired credentials scoped to Zero reach policy evaluation."""
    for changes in ({"exp": 1}, {"aud": "another-service"}, {"iss": "another-issuer"}):
        claims = {
            "sub": "dev-contributor",
            "aud": TOKEN_AUDIENCE,
            "iss": TOKEN_ISSUER,
            "iat": 1,
            "exp": 9999999999,
            "jti": "test",
            **changes,
        }
        token = jwt.encode(claims, KEY, algorithm="HS256")
        response = await client.post(
            "/sync/authorize",
            json={"resources": []},
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 401


def test_permission_trigger_columns_exist():
    """A renamed policy column cannot silently turn revocation into a no-op."""
    from pathlib import Path
    from runpy import run_path

    from ge_api.db.tables import Base

    migration = run_path(
        str(Path(__file__).parents[1] / "migrations/versions/20261018_sync_reads.py")
    )
    sources = migration["AUTHORIZATION_SOURCES"]

    for name, columns in sources.items():
        table = Base.metadata.tables[name]
        assert set(columns) <= set(table.c.keys()), name


async def test_task_visibility_change_invalidates_grant_without_retransform(
    client,
    session,
    users,
    sync_enabled,
):
    """A previously public row stops matching its stored grant in the same commit."""
    task = Task(
        org="sync-test",
        name="public",
        version=1,
        digest="sha256:" + "e" * 64,
        contributor_id="dev-contributor",
        title="Public",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.BENCHMARK,
    )
    session.add(task)
    await session.flush()
    token = await _token(client, "dev-reviewer")
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"resources": [{"kind": "task", "id": str(task.task_id)}]},
    )
    assert response.status_code == 200, response.text
    assert len(response.json()["allowed"]) == 1
    active_grants = (
        sa.select(sa.func.count())
        .select_from(SyncReadGrant)
        .join(
            SyncAuthorizationEpoch,
            SyncAuthorizationEpoch.version == SyncReadGrant.epoch,
        )
    )
    assert await session.scalar(active_grants) == 1
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert await session.scalar(active_grants) == 0


async def test_permission_change_during_identity_resolution_refuses_grant(
    client,
    api_app,
    session,
    users,
    sync_enabled,
    monkeypatch,
):
    """Resolve identity before the epoch lock, then refuse an intervening revocation."""
    token = await _token(client)
    identity = api_app.state.services.identity
    resolve = identity.principal_for

    async def changed(user_id):
        """Simulate revocation between identity resolution and grant serialization."""
        principal = await resolve(user_id)
        await session.execute(
            sa.update(User).where(User.user_id == user_id).values(is_active=False)
        )
        return principal

    monkeypatch.setattr(identity, "principal_for", changed)
    response = await client.post(
        "/sync/authorize",
        json={"resources": []},
        headers={"authorization": f"Bearer {token}"},
    )
    assert response.status_code == 503
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(SyncReadGrant)) == 0
    )


async def test_database_activation_is_required(client, session, users, api_app):
    """An API flag alone cannot issue grants without installed invalidation triggers."""
    api_app.state.api_settings = ApiSettings(
        zero_enabled=True, zero_signing_secret=SecretStr(KEY)
    )
    token = await _token(client)
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"resources": []},
    )
    assert response.status_code == 503
    assert await session.scalar(sa.select(SyncAuthorizationEpoch.enabled)) is False
    assert (
        await session.scalar(
            sa.text(
                "SELECT count(*) FROM pg_trigger "
                "WHERE tgname LIKE 'sync_authorization_%'"
            )
        )
        == 0
    )


async def test_disabled_database_writes_do_not_lock_authorization(isolated_engine):
    """REST writes do not wait for a locked, inactive authorization epoch."""
    async with isolated_engine.begin() as holder:
        await holder.execute(
            sa.text("SELECT * FROM sync_authorization_epoch FOR UPDATE")
        )
        async with isolated_engine.begin() as writer:
            await writer.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
            await writer.execute(
                sa.insert(User).values(user_id="sync-unlocked", role="contributor")
            )
            await writer.execute(
                sa.update(User)
                .where(User.user_id == "sync-unlocked")
                .values(is_active=False)
            )
            assert await writer.scalar(sa.select(SyncAuthorizationEpoch.version)) == 1


async def test_bulk_benchmark_reorder_invalidates_once(session, users, sync_enabled):
    """A full-member reorder advances the epoch once for the whole statement."""
    benchmark = CustomBenchmark(
        owner_id="dev-contributor",
        name="sync-reorder",
        domain_keys=[],
        capability_keys=[],
        taxonomy_version="test",
    )
    session.add(benchmark)
    await session.flush()
    members = [
        {
            "task_id": uuid4(),
            "org": "sync-reorder",
            "name": str(index),
            "version": 1,
            "digest": "sha256:" + f"{index:064x}",
            "title": "Reorder",
            "domain": "office",
            "state": ReviewState.DRAFT,
            "contributor_id": "dev-contributor",
        }
        for index in range(256)
    ]
    await session.execute(sa.insert(Task), members)
    await session.execute(
        sa.insert(CustomBenchmarkTask),
        [
            {
                "benchmark_id": benchmark.benchmark_id,
                "ordinal": index,
                "task_id": member["task_id"],
                "task_digest": member["digest"],
            }
            for index, member in enumerate(members)
        ],
    )
    before = await session.scalar(sa.select(SyncAuthorizationEpoch.version))
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        .values(ordinal=CustomBenchmarkTask.ordinal)
    )
    assert await session.scalar(sa.select(SyncAuthorizationEpoch.version)) == before + 1


async def test_watched_updates_compare_policy_columns_per_identity(
    session, users, sync_enabled
):
    """Ignore profile changes but invalidate cross-account role swaps."""
    before = await session.scalar(sa.select(SyncAuthorizationEpoch.version))
    await session.execute(sa.update(User).values(display_name="Updated profile"))
    assert await session.scalar(sa.select(SyncAuthorizationEpoch.version)) == before
    await session.execute(
        sa.update(User)
        .where(User.user_id.in_(["dev-admin", "dev-contributor"]))
        .values(
            role=sa.case(
                (User.user_id == "dev-admin", "contributor"), else_="admin"
            ).cast(User.role.type)
        )
    )
    assert await session.scalar(sa.select(SyncAuthorizationEpoch.version)) == before + 1


async def test_deactivation_clears_grants_and_reactivation_never_restores_them(
    client, session, users, sync_enabled
):
    """Deactivation clears grants; reactivation starts with a fresh barrier."""
    token = await _token(client)
    headers = {"authorization": f"Bearer {token}"}
    await session.execute(
        sa.insert(SyncReadGrant).values(
            user_id="dev-contributor",
            resource_kind="task",
            resource_id=uuid4(),
            epoch=await session.scalar(sa.select(SyncAuthorizationEpoch.version)),
        )
    )
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(false)"))
    disabled_epoch = await session.scalar(sa.select(SyncAuthorizationEpoch.version))
    assert await session.scalar(sa.select(SyncAuthorizationEpoch.enabled)) is False
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(SyncReadGrant)) == 0
    )
    assert (
        await session.scalar(
            sa.text(
                "SELECT count(*) FROM pg_trigger "
                "WHERE tgname LIKE 'sync_authorization_%'"
            )
        )
        == 0
    )
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 503
    await session.execute(
        sa.update(User).where(User.user_id == "dev-contributor").values(is_active=False)
    )
    assert (
        await session.scalar(sa.select(SyncAuthorizationEpoch.version))
        == disabled_epoch
    )
    await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    assert (
        await session.scalar(sa.select(SyncAuthorizationEpoch.version)) > disabled_epoch
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(SyncReadGrant)) == 0
    )
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 401


async def test_activation_waits_for_in_flight_authorization_writes(isolated_engine):
    """Activation waits for policy writes that started without invalidation."""
    async with isolated_engine.begin() as seed:
        await seed.execute(
            sa.insert(User).values(user_id="sync-activation", role="contributor")
        )
    async with isolated_engine.begin() as writer:
        await writer.execute(
            sa.update(User)
            .where(User.user_id == "sync-activation")
            .values(is_active=False)
        )
        with pytest.raises(sa.exc.DBAPIError, match="lock timeout"):
            async with isolated_engine.begin() as activation:
                await activation.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
                await activation.execute(
                    sa.text("SELECT set_sync_authorization_enabled(true)")
                )
    async with isolated_engine.begin() as activation:
        await activation.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
        assert (
            await activation.scalar(sa.select(SyncAuthorizationEpoch.enabled)) is True
        )
        assert (
            await activation.scalar(
                sa.select(User.is_active).where(User.user_id == "sync-activation")
            )
            is False
        )
