"""Self-service API keys: session only, capped, rate-limited, audited (TM-01)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import ApiKey, ApiKeyEvent
from ge_api.services import api_keys as api_keys_module
from ge_api.testing import as_user

KEYS = "/settings/api-keys"


@pytest.fixture(autouse=True)
def oidc_deployment(request, api_app):
    """These tests stand for an OIDC deployment; the dev-header test opts out."""
    from ge_api.deps import durable_keys_accepted

    if request.node.name == "test_a_dev_header_deployment_refuses_to_issue_keys":
        yield
        return
    api_app.dependency_overrides[durable_keys_accepted] = lambda: True
    yield
    api_app.dependency_overrides.pop(durable_keys_accepted, None)


async def create(client, label="laptop", user="dev-contributor", **extra):
    """POST a create as *user* through the browser-session (dev header) path."""
    return await client.post(
        KEYS, json={"label": label, **extra}, headers=as_user(user)
    )


async def test_a_created_key_is_shown_once_and_listed_without_its_secret(
    client, session, users
):
    """The secret comes back once; the list and the table hold only the prefix."""
    response = await create(client, expires_in_days=30)
    assert response.status_code == 201, response.text
    body = response.json()
    key, prefix = body["key"], body["api_key"]["prefix"]
    assert key.startswith(f"ge-sk-{prefix}.")
    listed = (await client.get(KEYS, headers=as_user("dev-contributor"))).json()
    assert [(k["prefix"], k["label"]) for k in listed] == [(prefix, "laptop")]
    # The deployment's key prefix comes from the server, never hard-coded in the page.
    assert listed[0]["starts_with"] == key.split(".", 1)[0]
    assert body["api_key"]["starts_with"] == key.split(".", 1)[0]
    assert key.split(".", 1)[1] not in str(listed)
    row = await session.get(ApiKey, prefix)
    salt, secret = row.salt, key.split(".", 1)[1]
    assert row.key_hash == api_keys_module._hash(secret, salt)
    assert row.expires_at is not None
    events = (
        await session.execute(sa.select(ApiKeyEvent.action, ApiKeyEvent.actor))
    ).all()
    assert [tuple(e) for e in events] == [("created", "owner")]


@pytest.mark.parametrize(
    ("method", "path"),
    [("get", KEYS), ("post", KEYS), ("delete", f"{KEYS}/0123456789ab")],
)
async def test_an_api_key_cannot_manage_keys(client, users, method, path):
    """A request signed in with a key is refused, so a leaked key mints nothing."""
    headers = {"Authorization": "Bearer ge-sk-dev-contributor"}
    kwargs = {"json": {"label": "x"}} if method == "post" else {}
    response = await getattr(client, method)(path, headers=headers, **kwargs)
    assert response.status_code == 403, response.text
    assert "browser session" in response.json()["detail"]


async def test_the_active_key_cap_refuses_with_409(client, session, users):
    """At the cap a create is refused until one is revoked; revoked keys never count."""
    old = datetime.now(UTC) - timedelta(days=2)
    for n in range(api_keys_module.MAX_ACTIVE_KEYS):
        session.add(
            ApiKey(
                prefix=f"{n:012x}",
                user_id="dev-contributor",
                salt="s",
                key_hash="h",
                created_at=old,
            )
        )
    await session.flush()
    response = await create(client)
    assert response.status_code == 409
    assert "revoke one first" in response.json()["detail"]
    revoked = await client.delete(
        f"{KEYS}/{0:012x}", headers=as_user("dev-contributor")
    )
    assert revoked.status_code == 204
    assert (await create(client)).status_code == 201


async def test_the_hourly_rate_refuses_with_429(client, users):
    """The sixth create inside an hour is refused, whatever was revoked meanwhile."""
    for _ in range(api_keys_module.MAX_KEYS_PER_HOUR):
        made = await create(client)
        assert made.status_code == 201
        prefix = made.json()["api_key"]["prefix"]
        assert (
            await client.delete(f"{KEYS}/{prefix}", headers=as_user("dev-contributor"))
        ).status_code == 204
    response = await create(client)
    assert response.status_code == 429
    assert "an hour" in response.json()["detail"]


async def test_revoke_is_owner_only_and_audited(client, session, users):
    """Another user's revoke is a 404 that changes nothing; the owner's is logged."""
    prefix = (await create(client)).json()["api_key"]["prefix"]
    other = await client.delete(f"{KEYS}/{prefix}", headers=as_user("dev-dev"))
    assert other.status_code == 404
    assert (await session.get(ApiKey, prefix)).revoked_at is None
    own = await client.delete(f"{KEYS}/{prefix}", headers=as_user("dev-contributor"))
    assert own.status_code == 204
    again = await client.delete(f"{KEYS}/{prefix}", headers=as_user("dev-contributor"))
    assert again.status_code == 404
    events = (
        await session.execute(
            sa.select(ApiKeyEvent.action, ApiKeyEvent.actor)
            .where(ApiKeyEvent.prefix == prefix)
            .order_by(ApiKeyEvent.event_id)
        )
    ).all()
    assert [tuple(e) for e in events] == [("created", "owner"), ("revoked", "owner")]


async def test_a_dev_header_deployment_refuses_to_issue_keys(client, users):
    """The dev backend never reads stored keys, so it hands out none."""
    response = await create(client)
    assert response.status_code == 409
    assert "OIDC" in response.json()["detail"]


async def test_a_key_expires_after_90_days_unless_told_otherwise(
    client, session, users
):
    """No expiry given means 90 days, never no expiry."""
    response = await create(client)
    assert response.status_code == 201
    prefix = response.json()["api_key"]["prefix"]
    row = await session.get(ApiKey, prefix)
    left = row.expires_at - datetime.now(UTC)
    assert timedelta(days=89, hours=23) < left <= timedelta(days=90)


@pytest.mark.parametrize("days", [None, 0, 366, 3650])
async def test_expiry_must_be_one_to_365_days(client, users, days):
    """A key that never expires, or lasts past a year, is refused."""
    response = await create(client, expires_in_days=days)
    assert response.status_code == 422


async def test_a_lab_account_cannot_make_push_keys(client, users):
    """`ge push` needs the contributor role, so a lab account gets no key for it."""
    response = await create(client, user="dev-lab")
    assert response.status_code == 403


async def test_the_list_holds_live_keys_only(client, session, users):
    """Revoked and expired keys leave the list, so it stays within the live cap."""
    live = (await create(client, label="live")).json()["api_key"]["prefix"]
    revoked = (await create(client, label="revoked")).json()["api_key"]["prefix"]
    expired = (await create(client, label="expired")).json()["api_key"]["prefix"]
    await client.delete(f"{KEYS}/{revoked}", headers=as_user("dev-contributor"))
    row = await session.get(ApiKey, expired)
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.commit()
    listed = (await client.get(KEYS, headers=as_user("dev-contributor"))).json()
    assert [k["prefix"] for k in listed] == [live]


async def test_create_and_revoke_commit_before_they_answer(client, users, monkeypatch):
    """The key exists before its secret is sent, and is gone before 204 is."""
    import inspect

    from sqlalchemy.ext.asyncio import AsyncSession

    inside: list[str] = []
    real_commit = AsyncSession.commit

    async def commit(self):
        """Note which key route, if any, is on the stack when a commit runs."""
        names = {frame.function for frame in inspect.stack()}
        inside.extend(names & {"create_api_key", "delete_api_key"})
        return await real_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)
    prefix = (await create(client)).json()["api_key"]["prefix"]
    assert inside == ["create_api_key"]
    revoked = await client.delete(
        f"{KEYS}/{prefix}", headers=as_user("dev-contributor")
    )
    assert revoked.status_code == 204
    assert inside == ["create_api_key", "delete_api_key"]


async def test_job_keys_count_against_neither_the_cap_nor_the_rate(
    client, session, users
) -> None:
    """Codex (PR 817): keys the platform issues for analysis jobs are not the owner's
    creates, so a run of launches never blocks the owner's own key."""
    expires = datetime.now(UTC) + timedelta(days=1)
    for index in range(api_keys_module.MAX_ACTIVE_KEYS):
        await api_keys_module.issue_job_key(
            session,
            "dev-contributor",
            key_prefix="ge_",
            label=f"ge-analyze {index}",
            expires_at=expires,
        )
    await session.commit()

    response = await create(client)

    assert response.status_code == 201, response.text
