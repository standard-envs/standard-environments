"""Self-service API keys: session only, capped, rate-limited, audited (TM-01)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import ApiKey, ApiKeyEvent
from ge_api.services import api_keys as api_keys_module
from ge_api.testing import as_user

KEYS = "/settings/api-keys"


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
