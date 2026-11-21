"""One SE key reaching every saved API key: a saved key reaches LiteLLM on its first
call, and each later edit or SE key stop reaches it through a gateway-sync ask."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_migrations import _alembic_config

from ge_api.db.tables import (
    GatewayKeyCredential,
    GatewaySyncAsk,
    SeKeyAccess,
    User,
    UserCredential,
)
from ge_api.db.tables.identity import ApiKey, Identity, IdentityDeletion
from ge_api.services import se_key_access
from ge_api.services.api_keys import list_own_keys_with_gateway_access
from ge_api.services.credentials import register_credential
from ge_api.services.se_key_access import (
    drain_sync_asks,
    hold_on_first_use,
    se_key_reaches_models,
    settle_record_switch,
    settle_saved_key,
)
from ge_api.services.worker_wakes import QUEUE_CHANNEL, WorkerWakes
from ge_api.testing import as_user, temporary_migrated_database, worker_sessions
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.saved_key_routes import saved_key_credential_name, se_key_bearer
from ge_core.models.user import Role

KEYS = "/settings/api-keys"
SAVED = "/settings/credentials"
FIRST_USE = "/internal/gateway/saved-keys"
PUBLIC = "https://gateway.example"
HOOK_TOKEN = "hook-token-for-tests"
OWNER = "dev-contributor"
OTHER = "dev-admin"
ANTHROPIC_KEY = "sk-ant-api03-one-se-key-A9x_Kd3Qw8Ex2m"
SECOND_KEY = "sk-ant-api03-one-se-key-second-B7y_Lm4R"
NEW_KEY = "sk-ant-api03-one-se-key-replaced-C5z_Np"


def _name(name: str, user: str = OWNER) -> str:
    """The LiteLLM credential a saved key named *name* sits under."""
    return saved_key_credential_name(user, name)


class _Gateway:
    """Records what the gateway was told, fails on request, and can run a side
    effect before or during a hold or mint, as a concurrent edit would land."""

    gateway_id = "https://gateway.test"

    def __init__(self) -> None:
        """Start with nothing said and nothing failing."""
        self.calls: list[tuple] = []
        self.failing: set[str] = set()
        self.during: dict[str, Callable[[], Awaitable[None]]] = {}
        self.before: dict[str, Callable[[], Awaitable[None]]] = {}

    @property
    def gateway_ids(self) -> frozenset[str]:
        """Only this gateway; no retired one is configured here."""
        return frozenset({self.gateway_id})

    async def _say(self, *call: object) -> None:
        """Note one call, or fail as an unreachable gateway would."""
        earlier = self.before.pop(str(call[0]), None)
        if earlier is not None:
            await earlier()
        if call[0] in self.failing:
            raise LiteLlmProxyError("LiteLLM was unreachable")
        self.calls.append(call)
        side_effect = self.during.pop(str(call[0]), None)
        if side_effect is not None:
            await side_effect()

    def named(self, name: str) -> list[tuple]:
        """The calls of one kind, in order."""
        return [call for call in self.calls if call[0] == name]

    async def hold_saved_key(self, name: str, route, api_key) -> None:
        """Note the value now held under this credential name."""
        await self._say("hold", name, route.credential_id, api_key.get_secret_value())

    async def retire_saved_key(self, name: str) -> None:
        """Note the credential was blanked."""
        await self._say("retire", name)

    async def set_record_switch(self, user_id: str, *, on: bool) -> None:
        """Note the person's call-record switch as written."""
        await self._say("record_switch", user_id, on)

    async def mint_se_key(
        self, *, prefix: str, bearer: str, user_id: str, days: int | None
    ) -> None:
        """Note the mint."""
        await self._say("mint", prefix, bearer, user_id, days)

    async def unblock_se_key(self, *, bearer: str) -> None:
        """Note the unblock of the key minted with this bearer."""
        await self._say("unblock_se_key", bearer)

    async def revoke_se_key(self, prefix: str, *, gateway_id: str) -> None:
        """Note the revoke by the SE key's alias and where it went."""
        await self._say("revoke_se_key", prefix, gateway_id)

    def held(self) -> set[str]:
        """The credential names whose last call left a value in them."""
        names: set[str] = set()
        for call in self.calls:
            if call[0] == "hold":
                names.add(call[1])
            elif call[0] == "retire":
                names.discard(call[1])
        return names


class _KeyStore(_Gateway):
    """A gateway that keeps the keys it mints and revokes as the proxy client does:
    it looks the alias up, then deletes only if the lookup found a key."""

    def __init__(self) -> None:
        """Start with no key minted and nothing waiting inside a revoke."""
        super().__init__()
        self.live: set[str] = set()
        self.bearers: dict[str, str] = {}
        self.after_lookup: Callable[[], Awaitable[None]] | None = None

    async def mint_se_key(
        self, *, prefix: str, bearer: str, user_id: str, days: int | None
    ) -> None:
        """Note the mint and keep the key it made."""
        await super().mint_se_key(
            prefix=prefix, bearer=bearer, user_id=user_id, days=days
        )
        self.bearers[bearer] = prefix
        self.live.add(prefix)

    async def unblock_se_key(self, *, bearer: str) -> None:
        """Refuse to unblock a key it no longer holds, as LiteLLM answers 404."""
        await super().unblock_se_key(bearer=bearer)
        if self.bearers.get(bearer) not in self.live:
            raise LiteLlmProxyError("Key not found.")

    async def revoke_se_key(self, prefix: str, *, gateway_id: str) -> None:
        """Look the alias up, run whatever lands between, then delete what was found."""
        await super().revoke_se_key(prefix, gateway_id=gateway_id)
        found = prefix in self.live
        between, self.after_lookup = self.after_lookup, None
        if between is not None:
            await between()
        if found:
            self.live.discard(prefix)


@pytest.fixture
def gateway(api_app, monkeypatch) -> _Gateway:
    """An OIDC deployment with own-key routing on, a hook token, and a recording
    gateway."""
    from ge_api.deps import durable_keys_accepted

    async def accept(*_args, **_kwargs) -> None:
        """Skip the live provider check on a saved key."""

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    fake = _Gateway()
    _switch(api_app, byok=True, lifecycle=fake)
    api_app.dependency_overrides[durable_keys_accepted] = lambda: True
    yield fake
    api_app.dependency_overrides.pop(durable_keys_accepted, None)


def _switch(api_app, *, byok: bool, lifecycle=None, token: str | None = HOOK_TOKEN):
    """Set the own-key switch and the hook token, and optionally the gateway."""
    services = api_app.state.services
    settings = services.settings
    api_app.state.services = dataclasses.replace(
        services,
        gateway_route_lifecycle=lifecycle or services.gateway_route_lifecycle,
        settings=settings.model_copy(
            update={
                "cheaperinference_byok_enabled": byok,
                "meter": settings.meter.model_copy(
                    update={
                        "litellm_public_base_url": PUBLIC,
                        "gateway_hook_token": token,
                    }
                ),
            }
        ),
    )


async def _save(
    client,
    *,
    label: str | None = "anthro_4",
    secret: str = ANTHROPIC_KEY,
    user: str = OWNER,
    provider: str = "anthropic",
    kind: str = "api_key",
):
    """POST a saved key through Settings, as the vault form does."""
    body = {"provider": provider, "kind": kind, "secret": secret}
    if label is not None:
        body["label"] = label
    return await client.post(SAVED, json=body, headers=as_user(user))


async def _saved_id(client, **kwargs) -> UUID:
    """Save a key and return its id."""
    response = await _save(client, **kwargs)
    assert response.status_code == 201, response.text
    return UUID(response.json()["credential_id"])


async def _se_key(client, user: str = OWNER) -> dict:
    """Make an SE key through Settings and return the response body."""
    response = await client.post(
        KEYS,
        json={"label": "beast", "expires_in_days": 30},
        headers=as_user(user),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _first_use(client, name: str, user: str = OWNER, token: str = HOOK_TOKEN):
    """Ask for a saved key as LiteLLM's hook does on an SE key call."""
    return await client.post(
        FIRST_USE,
        json={"user_id": user, "name": name},
        headers={"x-ge-gateway-token": token},
    )


def _sessions(session):
    """A session factory over the test's one session, as the worker's would be."""

    @asynccontextmanager
    async def factory() -> AsyncIterator:
        """The shared session; a failure rolls back to the last commit."""
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise

    return factory


async def _drain(session, gateway: _Gateway, api_app, *, byok: bool = True):
    """One pass over the gateway-sync asks, as the worker runs it."""
    return await drain_sync_asks(
        _sessions(session),
        gateway,
        api_app.state.services.secrets,
        byok_enabled=byok,
    )


async def _asks(session) -> list[tuple[str, str]]:
    """The asks waiting, as (kind, subject)."""
    rows = await session.execute(
        sa.select(GatewaySyncAsk.kind, GatewaySyncAsk.subject).order_by(
            GatewaySyncAsk.ask_id
        )
    )
    return [tuple(row) for row in rows]


async def test_an_se_key_mints_one_litellm_key_and_holds_nothing(
    client, users, gateway
):
    """Made, an SE key gets its own LiteLLM key; no saved key leaves the vault."""
    await _saved_id(client)

    made = await _se_key(client)

    prefix = made["api_key"]["prefix"]
    bearer = se_key_bearer(made["key"])
    assert made["reaches_models"] is True
    assert gateway.calls == [
        ("mint", prefix, bearer, OWNER, 30),
        ("unblock_se_key", bearer),
    ]


async def test_a_failed_unblock_revokes_the_blocked_key(
    client, session, users, gateway
):
    """A key the grant could not unblock is revoked and never confirmed, so the SE
    key reports it does not reach models."""
    gateway.failing.add("unblock_se_key")

    made = await _se_key(client)

    prefix = made["api_key"]["prefix"]
    assert made["reaches_models"] is False
    assert gateway.named("revoke_se_key") == [
        ("revoke_se_key", prefix, gateway.gateway_id)
    ]
    assert await _minted_at(session, prefix) is None


async def test_the_unblock_holds_no_database_transaction(
    client, users, gateway, monkeypatch
):
    """The grant ends its re-check's read before the unblock's gateway call, so a
    slow LiteLLM holds no pooled connection."""
    real_check = se_key_access._still_works
    grants: list = []
    open_during_unblock: list[bool] = []

    async def note_the_session(session, prefix: str) -> bool:
        """Keep the grant's session so the unblock can inspect it."""
        grants.append(session)
        return await real_check(session, prefix)

    async def look_at_the_grant() -> None:
        """Note whether the grant's session is inside a transaction."""
        open_during_unblock.append(grants[-1].in_transaction())

    monkeypatch.setattr(se_key_access, "_still_works", note_the_session)
    gateway.before["unblock_se_key"] = look_at_the_grant

    made = await _se_key(client)

    assert open_during_unblock == [False]
    assert made["reaches_models"] is True


async def test_a_stop_landing_before_the_unblock_leaves_no_live_key(
    client, session, users, gateway, api_app
):
    """A stop that deletes the key after the re-check makes LiteLLM refuse the
    unblock, so the grant revokes and confirms nothing."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)

    async def stop_first() -> None:
        """Deactivate the owner, run the stop, then reactivate the owner."""
        for active in (False, True):
            await session.execute(
                sa.update(User).where(User.user_id == OWNER).values(is_active=active)
            )
            await session.commit()
            if not active:
                await _drain(session, store, api_app)

    store.before["unblock_se_key"] = stop_first

    made = await _se_key(client)

    prefix = made["api_key"]["prefix"]
    assert made["reaches_models"] is False
    assert store.live == set()
    assert await _minted_at(session, prefix) is None


async def test_a_key_deleted_during_the_unblock_is_revoked(
    client, session, users, gateway, api_app
):
    """The confirmation cannot be stamped on a row deleted while the unblock ran, so
    the grant revokes the key it just unblocked."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)

    async def delete_the_key() -> None:
        """Delete the SE key, and its access row with it, mid-unblock."""
        await session.execute(sa.delete(ApiKey).where(ApiKey.user_id == OWNER))
        await session.commit()

    store.during["unblock_se_key"] = delete_the_key

    made = await _se_key(client)

    assert made["reaches_models"] is False
    assert store.live == set()


async def test_an_unblock_whose_answer_was_lost_is_revoked(
    client, session, users, gateway, api_app
):
    """LiteLLM may unblock the key and lose its answer; the grant cannot tell whether it
    applied, so it revokes the key and confirms nothing."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)

    async def answer_lost() -> None:
        """LiteLLM unblocked the key, and its answer never arrived."""
        raise LiteLlmProxyError("LiteLLM's answer timed out")

    store.during["unblock_se_key"] = answer_lost

    made = await _se_key(client)

    prefix = made["api_key"]["prefix"]
    assert made["reaches_models"] is False
    assert store.named("unblock_se_key") != []
    assert store.live == set()
    assert await _minted_at(session, prefix) is None


async def test_a_lost_unblock_whose_revoke_failed_is_stopped_with_its_se_key(
    client, session, users, gateway, api_app
):
    """The grant leaves the row unreleased when its revoke fails too, so revoking
    the SE key still deletes the unblocked key."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)

    async def answer_lost_and_gateway_down() -> None:
        """Lose the unblock's answer, then fail the grant's revoke."""
        store.failing.add("revoke_se_key")
        raise LiteLlmProxyError("LiteLLM's answer timed out")

    store.during["unblock_se_key"] = answer_lost_and_gateway_down

    made = await _se_key(client)

    prefix = made["api_key"]["prefix"]
    assert made["reaches_models"] is False
    assert store.live == {prefix}
    store.failing.discard("revoke_se_key")
    await client.delete(f"{KEYS}/{prefix}", headers=as_user(OWNER))
    await _drain(session, store, api_app)
    assert store.live == set()


async def test_a_saved_key_is_copied_into_litellm_on_its_first_call(
    client, session, users, gateway
):
    """The first call holds it under its owner's name for it, and records that."""
    saved = await _saved_id(client)

    response = await _first_use(client, "anthro_4")

    assert response.status_code == 204, response.text
    assert gateway.calls == [("hold", _name("anthro_4"), saved, ANTHROPIC_KEY)]
    held = await session.get(GatewayKeyCredential, saved, populate_existing=True)
    assert held.synced_name == "anthro_4"
    assert held.registered_at is not None


@pytest.mark.parametrize(
    ("name", "user"),
    [("nobody_saved_this", OWNER), ("anthro_4", OTHER)],
    ids=["unknown name", "another person's name"],
)
async def test_first_use_of_a_name_the_caller_does_not_own_is_404(
    client, users, gateway, name, user
):
    """Only the SE key's owner's live saved keys answer, so nothing leaks across."""
    await _saved_id(client)

    response = await _first_use(client, name, user=user)

    assert response.status_code == 404, response.text
    assert gateway.calls == []


async def test_first_use_of_a_revoked_saved_key_is_404(client, users, gateway):
    """A revoked key is never copied out of the vault again."""
    saved = await _saved_id(client)
    await client.delete(f"{SAVED}/{saved}", headers=as_user(OWNER))

    response = await _first_use(client, "anthro_4")

    assert response.status_code == 404, response.text
    assert gateway.calls == []


async def test_an_expired_saved_key_is_not_copied_and_lists_no_gateway_lines(
    client, session, users, gateway
):
    """Past its expiry a saved key is unusable, as runs already treat it."""
    saved = await _saved_id(client)
    await session.execute(
        sa.update(UserCredential)
        .where(UserCredential.credential_id == saved)
        .values(expires_at=datetime(2026, 1, 1, tzinfo=UTC))
    )
    await session.commit()

    response = await _first_use(client, "anthro_4")
    listed = await client.get(SAVED, headers=as_user(OWNER))

    assert response.status_code == 404, response.text
    assert gateway.calls == []
    assert [row["gateway_env"] for row in listed.json()] == [None]


async def test_first_use_of_a_sign_in_is_404(client, users, gateway):
    """Only saved API keys can be reached this way."""
    await _saved_id(
        client,
        label="claude_login",
        secret="sk-ant-oat01-" + "a" * 40,
        kind="oauth_subscription",
    )

    response = await _first_use(client, "claude_login")

    assert response.status_code == 404, response.text


async def test_first_use_of_someone_who_cannot_sign_in_is_404(
    client, session, users, gateway
):
    """A deactivated account's keys stay in the vault."""
    await _saved_id(client)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    await session.commit()

    response = await _first_use(client, "anthro_4")

    assert response.status_code == 404, response.text


@pytest.mark.parametrize("token", ["wrong-token", ""], ids=["wrong", "missing"])
async def test_first_use_needs_the_hook_token(client, users, gateway, token):
    """The route reads the vault, so only LiteLLM's hook may call it."""
    await _saved_id(client)

    response = await _first_use(client, "anthro_4", token=token)

    assert response.status_code == 401, response.text
    assert gateway.calls == []


async def test_first_use_is_refused_while_no_hook_token_is_set(
    client, api_app, users, gateway
):
    """An unset token turns the route off rather than letting anyone in."""
    await _saved_id(client)
    _switch(api_app, byok=True, token=None)

    response = await _first_use(client, "anthro_4", token="")

    assert response.status_code == 401, response.text


async def test_first_use_is_refused_while_own_key_routing_is_off(
    client, api_app, users, gateway
):
    """Off, no new saved key reaches the gateway."""
    await _saved_id(client)
    _switch(api_app, byok=False)

    response = await _first_use(client, "anthro_4")

    assert response.status_code == 503, response.text
    assert gateway.calls == []


async def test_a_name_outside_the_rule_never_reaches_the_vault(client, users, gateway):
    """The hook checks the name too; the route refuses one it could not have sent."""
    response = await _first_use(client, "Not Valid")

    assert response.status_code == 422, response.text


async def test_two_people_with_one_name_are_held_apart(client, users, gateway):
    """The credential name comes from the owner, so a shared name never collides."""
    mine = await _saved_id(client, label="main", user=OWNER)
    theirs = await _saved_id(client, label="main", user=OTHER, secret=SECOND_KEY)

    await _first_use(client, "main", user=OWNER)
    await _first_use(client, "main", user=OTHER)

    assert gateway.calls == [
        ("hold", _name("main", OWNER), mine, ANTHROPIC_KEY),
        ("hold", _name("main", OTHER), theirs, SECOND_KEY),
    ]


async def test_an_edit_to_a_key_never_called_says_nothing_to_the_gateway(
    client, session, users, gateway, api_app
):
    """It never left the vault, so its ask is answered with no call."""
    saved = await _saved_id(client)
    response = await client.patch(
        f"{SAVED}/{saved}", json={"secret": NEW_KEY}, headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    assert await _asks(session) == [("saved_key", str(saved))]

    assert await _drain(session, gateway, api_app) == (True, False)

    assert gateway.calls == []
    assert await _asks(session) == []


async def test_replacing_a_held_key_moves_its_value(
    client, session, users, gateway, api_app
):
    """The next call uses the new value, under the same name."""
    saved = await _saved_id(client)
    await _first_use(client, "anthro_4")
    gateway.calls.clear()

    await client.patch(
        f"{SAVED}/{saved}", json={"secret": NEW_KEY}, headers=as_user(OWNER)
    )
    await _drain(session, gateway, api_app)

    assert gateway.calls == [("hold", _name("anthro_4"), saved, NEW_KEY)]


async def test_renaming_a_held_key_holds_the_new_name_and_blanks_the_old(
    client, session, users, gateway, api_app
):
    """The new address works and the old one stops."""
    saved = await _saved_id(client, label="old_name")
    await _first_use(client, "old_name")
    gateway.calls.clear()

    await client.patch(
        f"{SAVED}/{saved}", json={"label": "new_name"}, headers=as_user(OWNER)
    )
    await _drain(session, gateway, api_app)

    assert gateway.calls == [
        ("retire", _name("old_name")),
        ("hold", _name("new_name"), saved, ANTHROPIC_KEY),
    ]


async def test_a_rename_left_half_done_is_finished_by_the_next_one(
    client, session, users, gateway, api_app
):
    """A name is recorded before a key lands under it, so no later rename forgets it."""
    saved = await _saved_id(client, label="first")
    await _first_use(client, "first")
    await client.patch(
        f"{SAVED}/{saved}", json={"label": "second"}, headers=as_user(OWNER)
    )
    gateway.failing.add("retire")
    assert await _drain(session, gateway, api_app) == (True, True)
    gateway.failing.clear()

    await client.patch(
        f"{SAVED}/{saved}", json={"label": "third"}, headers=as_user(OWNER)
    )
    await _drain(session, gateway, api_app)

    assert gateway.held() == {_name("third")}


async def test_a_settle_overtaken_by_another_blanks_the_name_it_wrote(
    client, session, users, gateway, api_app
):
    """Its own late write lands after the other settle blanked that name."""
    saved = await _saved_id(client, label="first")
    await _first_use(client, "first")
    await client.patch(
        f"{SAVED}/{saved}", json={"label": "second"}, headers=as_user(OWNER)
    )
    secrets = api_app.state.services.secrets

    async def renamed_and_settled_first() -> None:
        """A rename to third and its settle both finish before this write lands."""
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == saved)
            .values(label="third")
        )
        await session.commit()
        await settle_saved_key(session, gateway, secrets, saved, byok_enabled=True)

    gateway.before["hold"] = renamed_and_settled_first
    await settle_saved_key(session, gateway, secrets, saved, byok_enabled=True)

    assert gateway.held() == {_name("third")}


async def test_a_settle_that_runs_out_of_rounds_leaves_no_stale_name_live(
    client, session, users, gateway, api_app
):
    """Every write is overtaken by a rename and the last by another settle too; the
    settle blanks its last write, since nothing re-reads it."""
    saved = await _saved_id(client, label="first")
    await _first_use(client, "first")
    await client.patch(
        f"{SAVED}/{saved}", json={"label": "second"}, headers=as_user(OWNER)
    )
    secrets = api_app.state.services.secrets
    renames = iter(["third", "fourth", "fifth"])

    async def renamed_before_it_lands() -> None:
        """Rename once more; before the last write, another settle also finishes."""
        label = next(renames)
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == saved)
            .values(label=label)
        )
        await session.commit()
        if label == "fifth":
            await settle_saved_key(session, gateway, secrets, saved, byok_enabled=True)
        else:
            gateway.before["hold"] = renamed_before_it_lands

    gateway.before["hold"] = renamed_before_it_lands
    finished = await settle_saved_key(
        session, gateway, secrets, saved, byok_enabled=True
    )

    assert not finished
    assert gateway.held() == {_name("fifth")}


@pytest.mark.parametrize(
    ("edit", "live_after"),
    [({"label": "new"}, {"new"}), ({"revoked_at": datetime.now(UTC)}, set())],
    ids=["rename", "revoke"],
)
async def test_a_first_use_that_loses_its_reply_leaves_no_stale_value_live(
    engine, tmp_path, edit, live_after
):
    """A first use's write lands after an edit's settle and loses its reply; the
    first use blanks it, since no later settle knows that write landed."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    gateway = _Gateway()
    user_id = f"settle-race-{uuid4()}"
    store = LocalFileSecretStore(tmp_path / "settle-race")
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.commit()
        credential = await register_credential(
            setup,
            store,
            user_id=user_id,
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.API_KEY,
            secret=ANTHROPIC_KEY,
            salt="settle-race",
            label="old",
        )
        await setup.commit()
    saved = credential.credential_id

    async def lost_reply() -> None:
        """The first use's write has landed; its answer never comes back."""
        raise LiteLlmProxyError("the reply was lost")

    async def edited_and_settled_while_writing() -> None:
        """The edit and the worker's settle finish before this write lands."""
        async with factory() as editor:
            await editor.execute(
                sa.update(UserCredential)
                .where(UserCredential.credential_id == saved)
                .values(**edit)
            )
            await editor.commit()
        async with factory() as worker:
            await settle_saved_key(worker, gateway, store, saved, byok_enabled=True)
        gateway.during["hold"] = lost_reply

    try:
        gateway.before["hold"] = edited_and_settled_while_writing
        async with factory() as first_use:
            with pytest.raises(LiteLlmProxyError):
                await hold_on_first_use(
                    first_use, gateway, store, user_id=user_id, name="old"
                )

        assert gateway.held() == {_name(name, user_id) for name in live_after}
    finally:
        async with engine.begin() as connection:
            for table, column in (
                (GatewayKeyCredential, GatewayKeyCredential.credential_id),
                (UserCredential, UserCredential.credential_id),
            ):
                await connection.execute(sa.delete(table).where(column == saved))
            await connection.execute(
                sa.delete(GatewaySyncAsk).where(GatewaySyncAsk.subject == str(saved))
            )
            await connection.execute(sa.delete(User).where(User.user_id == user_id))


async def test_revoking_a_held_key_blanks_it(client, session, users, gateway, api_app):
    """Blanked, never deleted: a missing credential falls back to the gateway's key."""
    saved = await _saved_id(client)
    await _first_use(client, "anthro_4")
    gateway.calls.clear()

    await client.delete(f"{SAVED}/{saved}", headers=as_user(OWNER))
    await _drain(session, gateway, api_app)

    assert gateway.calls == [("retire", _name("anthro_4"))]
    held = await session.get(GatewayKeyCredential, saved, populate_existing=True)
    assert held.retired_at is not None


async def test_a_failed_sync_keeps_its_ask_for_the_retry(
    client, session, users, gateway, api_app
):
    """A failed write leaves its name blank and the ask, and the next pass finishes."""
    saved = await _saved_id(client)
    await _first_use(client, "anthro_4")
    gateway.calls.clear()
    await client.patch(
        f"{SAVED}/{saved}", json={"secret": NEW_KEY}, headers=as_user(OWNER)
    )
    gateway.failing.add("hold")

    assert await _drain(session, gateway, api_app) == (True, True)
    assert gateway.calls == [("retire", _name("anthro_4"))]
    assert await _asks(session) == [("saved_key", str(saved))]

    gateway.failing.clear()
    assert await _drain(session, gateway, api_app) == (True, False)
    assert gateway.calls == [
        ("retire", _name("anthro_4")),
        ("hold", _name("anthro_4"), saved, NEW_KEY),
    ]
    assert await _asks(session) == []


async def test_a_rename_landing_during_a_first_use_still_reaches_the_gateway(
    client, session, users, gateway
):
    """No lock: the first use reads the key again after writing it, and follows."""
    saved = await _saved_id(client, label="before")

    async def rename() -> None:
        """Commit a rename while the first copy is in flight."""
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == saved)
            .values(label="after")
        )
        await session.commit()

    gateway.during["hold"] = rename

    response = await _first_use(client, "before")

    assert response.status_code == 204, response.text
    assert gateway.calls == [
        ("hold", _name("before"), saved, ANTHROPIC_KEY),
        ("retire", _name("before")),
        ("hold", _name("after"), saved, ANTHROPIC_KEY),
    ]


async def test_the_own_key_switch_off_still_blanks_a_revoked_key(
    client, session, users, gateway, api_app
):
    """Off, an edit stays in the vault, but a revoke still reaches the gateway."""
    saved = await _saved_id(client)
    await _first_use(client, "anthro_4")
    gateway.calls.clear()

    await client.patch(
        f"{SAVED}/{saved}", json={"secret": NEW_KEY}, headers=as_user(OWNER)
    )
    await _drain(session, gateway, api_app, byok=False)
    assert gateway.calls == []

    await client.delete(f"{SAVED}/{saved}", headers=as_user(OWNER))
    await _drain(session, gateway, api_app, byok=False)
    assert gateway.calls == [("retire", _name("anthro_4"))]


async def test_revoking_an_se_key_stops_its_litellm_key(
    client, session, users, gateway, api_app
):
    """The revoke's commit asks for the stop, and the pass records it."""
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    gateway.calls.clear()

    response = await client.delete(f"{KEYS}/{prefix}", headers=as_user(OWNER))
    assert response.status_code == 204, response.text
    await _drain(session, gateway, api_app)

    assert gateway.calls == [("revoke_se_key", prefix, gateway.gateway_id)]
    row = await session.get(SeKeyAccess, prefix, populate_existing=True)
    assert row.released_at is not None


async def test_deactivating_an_account_stops_its_se_keys(
    client, session, users, gateway, api_app
):
    """No app path does this yet; a hand edit still reaches the gateway."""
    made = await _se_key(client)
    gateway.calls.clear()

    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    await session.commit()
    await _drain(session, gateway, api_app)

    prefix = made["api_key"]["prefix"]
    assert gateway.calls == [("revoke_se_key", prefix, gateway.gateway_id)]


async def test_a_deleted_identity_stops_its_owners_se_keys(
    client, session, users, gateway, api_app
):
    """A provider deletion tombstones the account, so its SE keys stop too."""
    made = await _se_key(client)
    session.add(Identity(provider="oidc:test", subject="sub-owner", user_id=OWNER))
    await session.commit()
    gateway.calls.clear()

    session.add(
        IdentityDeletion(
            provider="oidc:test",
            subject="sub-owner",
            event_id="event_1",
            deleted_at=datetime.now(UTC),
        )
    )
    await session.commit()
    await _drain(session, gateway, api_app)

    prefix = made["api_key"]["prefix"]
    assert gateway.calls == [("revoke_se_key", prefix, gateway.gateway_id)]


async def test_a_deleted_se_key_row_is_still_stopped(
    client, session, users, gateway, api_app
):
    """A cascade from its key or owner leaves an ask naming its prefix and gateway."""
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    gateway.calls.clear()

    await session.execute(sa.delete(ApiKey).where(ApiKey.prefix == prefix))
    await session.commit()
    await _drain(session, gateway, api_app)

    assert gateway.calls == [("revoke_se_key", prefix, gateway.gateway_id)]


async def test_a_revoke_during_the_mint_is_still_stopped(
    client, session, users, gateway, api_app
):
    """The worker may settle it before the key exists, so the grant asks again."""

    async def revoke_meanwhile() -> None:
        """Revoke the just-issued key while its LiteLLM key is being minted."""
        await session.execute(
            sa.update(ApiKey)
            .where(ApiKey.user_id == OWNER, ApiKey.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )
        await session.commit()

    gateway.during["mint"] = revoke_meanwhile

    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    assert set(await _asks(session)) == {("se_key", prefix)}
    await _drain(session, gateway, api_app)

    assert gateway.named("revoke_se_key") == [
        ("revoke_se_key", prefix, gateway.gateway_id)
    ]
    assert gateway.named("unblock_se_key") == []


async def test_a_key_deleted_during_the_mint_is_still_stopped(
    client, session, users, gateway, api_app
):
    """The worker may stop it before LiteLLM has it, and no row is left to reopen."""

    async def deleted_and_stopped_first() -> None:
        """Delete the just-issued key, and settle its stop, before the mint lands."""
        await session.execute(sa.delete(ApiKey).where(ApiKey.user_id == OWNER))
        await session.commit()
        await _drain(session, gateway, api_app)

    gateway.before["mint"] = deleted_and_stopped_first

    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    await _drain(session, gateway, api_app)

    last = [call for call in gateway.calls if call[0] in {"mint", "revoke_se_key"}][-1]
    assert last == ("revoke_se_key", prefix, gateway.gateway_id)


# Review note: this race stays beside the other stop-during-mint tests, sharing their
# _Gateway fake, gateway fixture, _drain and _asks; splitting the SE-key lifecycle
# tests out would move tests and helpers this change does not otherwise touch.
async def test_a_mint_landing_inside_a_stops_revoke_is_still_revoked(
    client, session, users, gateway, api_app
):
    """A stop that looked the alias up before the mint, and then marked the key
    released, must not let the grant's later ask skip the key the mint made."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)
    looked_up, go_on = asyncio.Event(), asyncio.Event()
    stopping: list[asyncio.Task] = []

    async def wait_inside_revoke() -> None:
        """Hold the stop between its lookup and its delete until the grant is done."""
        looked_up.set()
        await go_on.wait()

    async def revoke_and_start_the_stop() -> None:
        """Revoke the just-issued key and run its stop up to the lookup, pre-mint."""
        await session.execute(
            sa.update(ApiKey)
            .where(ApiKey.user_id == OWNER, ApiKey.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )
        await session.commit()
        store.after_lookup = wait_inside_revoke
        stopping.append(asyncio.create_task(_drain(session, store, api_app)))
        await looked_up.wait()

    store.before["mint"] = revoke_and_start_the_stop

    made = await _se_key(client)
    go_on.set()
    await stopping[0]
    await _drain(session, store, api_app)

    prefix = made["api_key"]["prefix"]
    assert ("mint", prefix) in [call[:2] for call in store.calls]
    assert store.live == set()
    assert await _asks(session) == []


async def test_an_owner_reactivated_while_a_stop_looks_the_key_up_gets_no_live_key(
    client, session, users, gateway, api_app
):
    """A stop whose empty lookup answers after the owner is reactivated and the grant's
    re-check ran must still leave the key the mint made revoked and unconfirmed."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)
    looked_up, go_on = asyncio.Event(), asyncio.Event()
    stopping: list[asyncio.Task] = []

    async def wait_inside_revoke() -> None:
        """Hold the stop between its lookup and its delete until the grant is done."""
        looked_up.set()
        await go_on.wait()

    async def deactivate_start_the_stop_and_reactivate() -> None:
        """Run the stop to its lookup while the owner is inactive, then reactivate."""
        for active in (False, True):
            await session.execute(
                sa.update(User).where(User.user_id == OWNER).values(is_active=active)
            )
            await session.commit()
            if not active:
                store.after_lookup = wait_inside_revoke
                stopping.append(asyncio.create_task(_drain(session, store, api_app)))
                await looked_up.wait()

    store.before["mint"] = deactivate_start_the_stop_and_reactivate

    made = await _se_key(client)
    go_on.set()
    await stopping[0]
    await _drain(session, store, api_app)

    prefix = made["api_key"]["prefix"]
    assert ("mint", prefix) in [call[:2] for call in store.calls]
    assert store.live == set()
    assert await _asks(session) == []
    assert await _minted_at(session, prefix) is None


async def test_a_stop_landing_during_the_grants_recheck_is_still_seen(
    client, session, users, gateway, api_app, monkeypatch
):
    """A stop that commits while the grant's works check runs is seen, so the key a
    lost mint made after that stop's empty lookup is still revoked."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)
    real_check = se_key_access._still_works
    stopped: list[bool] = []

    async def answer_lost() -> None:
        """LiteLLM has not made the key yet, and its answer never arrives."""
        raise LiteLlmProxyError("LiteLLM's answer timed out")

    async def stop_then_check(*args) -> bool:
        """On the grant's check, a worker's own session deactivates the owner, stops the
        key and reactivates; then the lost mint's key lands."""
        if not stopped:
            stopped.append(True)
            worker = async_sessionmaker(
                bind=await session.connection(),
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )()
            async with worker:
                for active in (False, True):
                    await worker.execute(
                        sa.update(User)
                        .where(User.user_id == OWNER)
                        .values(is_active=active)
                    )
                    await worker.commit()
                    if not active:
                        await _drain(worker, store, api_app)
            store.live.add(store.named("mint")[0][1])
        return await real_check(*args)

    store.during["mint"] = answer_lost
    monkeypatch.setattr(se_key_access, "_still_works", stop_then_check)

    made = await _se_key(client)
    await _drain(session, store, api_app)

    prefix = made["api_key"]["prefix"]
    assert stopped == [True]
    assert made["reaches_models"] is False
    assert store.live == set()
    assert await _asks(session) == []
    assert await _minted_at(session, prefix) is None


async def test_a_reactivation_after_the_grants_failed_check_keeps_the_release(
    client, session, users, gateway, api_app, monkeypatch
):
    """A grant whose works check failed before a reactivation keeps the stop's release,
    so the key a lost mint made after that stop's empty lookup is still revoked."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)
    real_check = se_key_access._still_works
    stopped: list[bool] = []

    async def answer_lost() -> None:
        """LiteLLM has not made the key yet, and its answer never arrives."""
        raise LiteLlmProxyError("LiteLLM's answer timed out")

    async def stop_around_check(*args) -> bool:
        """A worker deactivates the owner and stops the key, the grant's check fails,
        the worker reactivates the owner, and then the lost mint's key lands."""
        if stopped:
            return await real_check(*args)
        stopped.append(True)
        worker = async_sessionmaker(
            bind=await session.connection(),
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )()
        owner = sa.update(User).where(User.user_id == OWNER)
        async with worker:
            await worker.execute(owner.values(is_active=False))
            await worker.commit()
            await _drain(worker, store, api_app)
            works = await real_check(*args)
            await worker.execute(owner.values(is_active=True))
            await worker.commit()
        store.live.add(store.named("mint")[0][1])
        return works

    store.during["mint"] = answer_lost
    monkeypatch.setattr(se_key_access, "_still_works", stop_around_check)

    made = await _se_key(client)
    await _drain(session, store, api_app)

    prefix = made["api_key"]["prefix"]
    assert stopped == [True]
    assert made["reaches_models"] is False
    assert store.live == set()
    assert await _asks(session) == []
    assert await _minted_at(session, prefix) is None


async def test_a_lost_mint_asks_a_stop_while_a_release_is_still_committing(
    client, session, users, gateway, api_app, monkeypatch
):
    """The grant's re-check cannot see a release still committing, so a lost mint asks
    its own stop, which revokes the key landing after the first stop's empty lookup."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)
    held, go_on = asyncio.Event(), asyncio.Event()
    stopping: list[asyncio.Task] = []

    @asynccontextmanager
    async def worker_session() -> AsyncIterator:
        """A worker's own session whose commits wait until the grant has answered."""
        # The bound connection itself: asking the test session for it opens a savepoint
        # around the worker's own, and the reactivation's commit would release both.
        worker = async_sessionmaker(
            bind=session.bind,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )()
        commit = worker.commit

        async def hold_commit() -> None:
            """Commit only once the grant's re-check is done."""
            held.set()
            await go_on.wait()
            await commit()

        monkeypatch.setattr(worker, "commit", hold_commit)
        async with worker:
            yield worker

    async def stop_mid_mint() -> None:
        """Deactivate the owner, run the stop up to its held release, reactivate the
        owner, then lose the mint's answer before LiteLLM has made the key."""
        owner = sa.update(User).where(User.user_id == OWNER)
        await session.execute(owner.values(is_active=False))
        await session.commit()
        stopping.append(
            asyncio.create_task(
                drain_sync_asks(
                    worker_session,
                    store,
                    api_app.state.services.secrets,
                    byok_enabled=True,
                )
            )
        )
        # Waits on the stop too, so a stop that ends without committing fails the test.
        waiting = asyncio.ensure_future(held.wait())
        await asyncio.wait({waiting, stopping[0]}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        await session.execute(owner.values(is_active=True))
        await session.commit()
        raise LiteLlmProxyError("LiteLLM's answer timed out")

    store.during["mint"] = stop_mid_mint

    made = await _se_key(client)
    go_on.set()
    await stopping[0]
    prefix = made["api_key"]["prefix"]
    revoke = ("revoke_se_key", prefix, store.gateway_id)
    assert store.named("revoke_se_key") == [revoke]
    store.live.add(prefix)
    await _drain(session, store, api_app)

    assert made["reaches_models"] is False
    assert store.live == set()
    assert store.named("revoke_se_key") == [revoke, revoke]
    assert await _asks(session) == []
    assert await _minted_at(session, prefix) is None


async def test_a_lost_mint_with_no_stop_keeps_its_key_blocked(
    client, session, users, gateway, api_app
):
    """The ask a lost mint writes finds the key unreleased and working, so it revokes
    nothing, and the grant never unblocks the key LiteLLM made."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)

    async def answer_lost() -> None:
        """LiteLLM made the key, and its answer never arrived."""
        store.live.add(store.named("mint")[0][1])
        raise LiteLlmProxyError("LiteLLM's answer timed out")

    store.during["mint"] = answer_lost
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    assert await _asks(session) == [("se_key", prefix)]

    await _drain(session, store, api_app)

    row = await session.get(SeKeyAccess, prefix, populate_existing=True)
    assert row is not None and row.released_at is None
    assert store.named("revoke_se_key") == []
    assert store.live == {prefix}
    assert store.named("unblock_se_key") == []
    assert await _asks(session) == []
    assert await _minted_at(session, prefix) is None
    assert made["reaches_models"] is False


def _stop_an_owner_mid_mint(session, store: _KeyStore, api_app) -> None:
    """Before the mint lands, deactivate the owner, run the stop, then reactivate."""

    async def deactivate_stop_and_reactivate() -> None:
        """Stop the new key before LiteLLM holds it, then reactivate its owner."""
        for active in (False, True):
            await session.execute(
                sa.update(User).where(User.user_id == OWNER).values(is_active=active)
            )
            await session.commit()
            if not active:
                await _drain(session, store, api_app)

    store.before["mint"] = deactivate_stop_and_reactivate


async def _minted_at(session, prefix: str) -> datetime | None:
    """The key's recorded gateway confirmation, read fresh."""
    session.expire_all()
    return await session.scalar(
        sa.select(SeKeyAccess.minted_at).where(SeKeyAccess.prefix == prefix)
    )


async def test_an_owner_reactivated_during_the_mint_gets_no_live_key(
    client, session, users, gateway, api_app
):
    """The stop revoked before the key existed, so the grant asks for another stop,
    which revokes the key the mint made, and leaves it unconfirmed."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)
    _stop_an_owner_mid_mint(session, store, api_app)

    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    await _drain(session, store, api_app)

    assert ("mint", prefix) in [call[:2] for call in store.calls]
    assert store.live == set()
    assert made["reaches_models"] is False
    assert await _minted_at(session, prefix) is None


async def test_a_failed_revoke_after_a_stop_during_the_mint_is_logged_and_retried(
    client, session, users, gateway, api_app, caplog
):
    """A failed revoke of that key is logged and its ask kept, so the next pass
    revokes it even though the owner works and the row is released."""
    store = _KeyStore()
    _switch(api_app, byok=True, lifecycle=store)
    _stop_an_owner_mid_mint(session, store, api_app)

    async def gateway_goes_down() -> None:
        """Fail every revoke from the moment the key exists."""
        store.failing.add("revoke_se_key")

    store.during["mint"] = gateway_goes_down
    with caplog.at_level(logging.WARNING, logger=se_key_access.__name__):
        made = await _se_key(client)
        prefix = made["api_key"]["prefix"]
        assert await _drain(session, store, api_app) == (True, True)

    assert store.live == {prefix}
    assert await _asks(session) == [("se_key", prefix)]
    assert any(
        prefix in record.getMessage()
        and "LiteLLM was unreachable" in record.getMessage()
        for record in caplog.records
    )
    store.failing.discard("revoke_se_key")
    await _drain(session, store, api_app)
    assert store.live == set()
    assert await _asks(session) == []
    assert await _minted_at(session, prefix) is None


async def test_a_mint_whose_answer_was_lost_is_still_stopped_on_revoke(
    client, session, users, gateway, api_app
):
    """The row lands before the mint, so a key LiteLLM made unseen is revoked too."""

    async def answer_lost() -> None:
        """LiteLLM made the key, and its answer never arrived."""
        raise LiteLlmProxyError("LiteLLM's answer timed out")

    gateway.during["mint"] = answer_lost
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    assert made["reaches_models"] is False

    await client.delete(f"{KEYS}/{prefix}", headers=as_user(OWNER))
    await _drain(session, gateway, api_app)

    assert gateway.named("revoke_se_key") == [
        ("revoke_se_key", prefix, gateway.gateway_id)
    ]


async def test_a_live_se_key_is_not_stopped_by_a_stray_ask(
    client, session, users, gateway, api_app
):
    """The pass checks the key itself, so only a key that stopped working is revoked."""
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    session.add(
        GatewaySyncAsk(kind="se_key", subject=prefix, gateway_id=gateway.gateway_id)
    )
    await session.commit()
    gateway.calls.clear()

    await _drain(session, gateway, api_app)

    assert gateway.calls == []
    assert await _asks(session) == []


async def test_each_live_saved_api_key_lists_its_own_gateway_lines(
    client, users, gateway
):
    """Each row shows its provider's lines; sign-ins and revoked rows show none."""
    await _saved_id(client)
    await _saved_id(
        client,
        label="oai_main",
        provider="openai",
        secret="sk-proj-" + "Q7rLm2Xv" * 6,
    )
    await _saved_id(
        client,
        label="claude_login",
        secret="sk-ant-oat01-" + "a" * 40,
        kind="oauth_subscription",
    )
    gone = await _saved_id(client, label="gone", secret=SECOND_KEY)
    revoked = await client.delete(f"{SAVED}/{gone}", headers=as_user(OWNER))
    assert revoked.status_code == 200, revoked.text

    listed = await client.get(
        SAVED, params={"include_revoked": True}, headers=as_user(OWNER)
    )

    assert listed.status_code == 200, listed.text
    lines = {row["label"]: row["gateway_env"] for row in listed.json()}
    assert lines == {
        "anthro_4": {
            "ANTHROPIC_AUTH_TOKEN": "<your SE key>",
            "ANTHROPIC_BASE_URL": f"{PUBLIC}/k/anthro_4",
        },
        "oai_main": {
            "OPENAI_API_KEY": "<your SE key>",
            "OPENAI_BASE_URL": f"{PUBLIC}/k/oai_main/v1",
        },
        "claude_login": None,
        "gone": None,
    }


async def test_no_gateway_url_on_a_new_key_while_own_key_routing_is_off(
    client, api_app, users, gateway
):
    """The page reads a URL with no models as a failed setup, so none is sent here."""
    _switch(api_app, byok=False, lifecycle=gateway)

    made = await _se_key(client)

    assert made["reaches_models"] is False
    assert made["gateway_base_url"] is None


def test_the_checked_in_openapi_names_the_gateway_fields_settings_returns() -> None:
    """Clients built from `openapi.json` see what Settings sends for SE keys."""
    path = Path(__file__).resolve().parents[1] / "openapi.json"
    schemas = json.loads(path.read_text())["components"]["schemas"]

    assert {"reaches_models", "gateway_base_url"} <= set(
        schemas["ApiKeyCreated"]["properties"]
    )
    assert "reaches_models" in schemas["ApiKeyRead"]["properties"]
    assert "gateway_env" in schemas["UserCredentialRead"]["properties"]


async def test_no_gateway_lines_while_own_key_routing_is_off(
    client, api_app, users, gateway
):
    """With the switch off an SE key reaches no model, so no row offers lines."""
    await _saved_id(client)
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        settings=services.settings.model_copy(
            update={"cheaperinference_byok_enabled": False}
        ),
    )

    listed = await client.get(SAVED, headers=as_user(OWNER))

    assert [row["gateway_env"] for row in listed.json()] == [None]


async def test_a_failed_recheck_after_the_mint_revokes_the_gateway_key(
    client, users, gateway, monkeypatch
):
    """A revoke during the mint may go unseen, so the gateway key is revoked unasked."""

    async def raises(*_args) -> bool:
        """Fail as a database hiccup after the mint would."""
        raise RuntimeError("the database went away")

    monkeypatch.setattr("ge_api.services.se_key_access._still_works", raises)

    made = await _se_key(client)

    prefix = made["api_key"]["prefix"]
    assert made["key"].startswith("ge-sk-")
    assert made["reaches_models"] is False
    assert gateway.named("revoke_se_key") == [
        ("revoke_se_key", prefix, gateway.gateway_id)
    ]


async def test_a_gateway_outage_still_gives_the_key_and_says_models_are_off(
    client, session, users, gateway
):
    """The CLI key still works; only the part the plaintext was needed for is lost."""
    gateway.failing.add("mint")

    made = await _se_key(client)

    assert made["key"].startswith("ge-sk-")
    assert made["reaches_models"] is False
    row = await session.get(SeKeyAccess, made["api_key"]["prefix"])
    assert row is not None and row.released_at is None


@pytest.mark.parametrize("label", ["Anthropic 4", "has-dash", "UPPER", "a b"])
async def test_a_name_outside_the_rule_is_refused(client, users, gateway, label):
    """The name is an address, so it has to work in a URL."""
    response = await _save(client, label=label)

    assert response.status_code == 422, response.text


async def test_a_rename_outside_the_rule_is_refused(client, users, gateway):
    """Renames meet the same rule as a new key."""
    saved = await _saved_id(client)

    response = await client.patch(
        f"{SAVED}/{saved}", json={"label": "Not Valid"}, headers=as_user(OWNER)
    )

    assert response.status_code == 422, response.text


async def test_a_name_you_already_use_is_refused(client, users, gateway):
    """One name, one saved key: otherwise the URL could not pick between them."""
    await _saved_id(client, label="main")

    response = await _save(client, label="main", secret=SECOND_KEY)

    assert response.status_code == 409, response.text
    assert "main" in response.json()["detail"]


async def test_a_rename_onto_a_used_name_is_refused(client, users, gateway):
    """Renaming meets the same uniqueness as adding."""
    await _saved_id(client, label="first")
    second = await _saved_id(client, label="second", secret=SECOND_KEY)

    response = await client.patch(
        f"{SAVED}/{second}", json={"label": "first"}, headers=as_user(OWNER)
    )

    assert response.status_code == 409, response.text


async def test_a_revoked_saved_keys_name_can_be_used_again(client, users, gateway):
    """Replacing a key by revoke-and-add keeps the same URL working."""
    first = await _saved_id(client, label="main")
    await client.delete(f"{SAVED}/{first}", headers=as_user(OWNER))

    response = await _save(client, label="main", secret=SECOND_KEY)

    assert response.status_code == 201, response.text


async def test_a_blank_name_takes_the_providers_and_is_numbered(client, users, gateway):
    """Nobody has to invent a name, and a second default never collides."""
    first = await _save(client, label=None)
    second = await _save(client, label=None, secret=SECOND_KEY)

    assert first.json()["label"] == "anthropic"
    assert second.json()["label"] == "anthropic_2"


RECORDING = "/settings/gateway-calls"


async def test_turning_recording_off_and_on_reaches_the_gateway(
    client, session, users, gateway, api_app
):
    """Each change asks once in its own commit; the worker writes the switch the
    record callback reads on the next call."""
    response = await client.get(RECORDING, headers=as_user(OWNER))
    assert response.json() == {"record": True}

    response = await client.put(
        RECORDING, json={"record": False}, headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    assert await _asks(session) == [("record_switch", OWNER)]
    assert await _drain(session, gateway, api_app) == (True, False)
    await client.put(RECORDING, json={"record": True}, headers=as_user(OWNER))
    await _drain(session, gateway, api_app)

    assert gateway.named("record_switch") == [
        ("record_switch", OWNER, False),
        ("record_switch", OWNER, True),
    ]
    assert await _asks(session) == []
    response = await client.get(RECORDING, headers=as_user(OWNER))
    assert response.json() == {"record": True}


async def test_a_switch_settle_overtaken_by_another_writes_the_newer_value(
    session, users, gateway
):
    """Two workers on one database: its "on" lands after the other wrote a newer "off",
    so it re-reads and writes off, as saved keys do."""

    async def turned_off_and_settled_first() -> None:
        """The person turns recording off and another settle writes it first."""
        await session.execute(
            sa.update(User)
            .where(User.user_id == OWNER)
            .values(record_gateway_calls=False)
        )
        await session.commit()
        await settle_record_switch(session, gateway, OWNER)

    gateway.before["record_switch"] = turned_off_and_settled_first
    await settle_record_switch(session, gateway, OWNER)

    assert gateway.named("record_switch")[-1] == ("record_switch", OWNER, False)


async def test_a_switch_settle_overtaken_every_round_keeps_its_asks(
    session, users, gateway, api_app
):
    """Every write is overtaken by a newer change, so the drain fails it and keeps the
    asks for the retry instead of deleting them as settled."""
    ask = GatewaySyncAsk(kind="record_switch", subject=OWNER)
    session.add(ask)
    await session.commit()
    ask_id = ask.ask_id
    values = iter([False, True, False])

    async def changed_before_it_lands() -> None:
        """The person flips recording again while this write is in flight."""
        await session.execute(
            sa.update(User)
            .where(User.user_id == OWNER)
            .values(record_gateway_calls=next(values))
        )
        await session.commit()
        gateway.before["record_switch"] = changed_before_it_lands

    gateway.before["record_switch"] = changed_before_it_lands

    assert await _drain(session, gateway, api_app) == (True, True)
    assert await session.get(GatewaySyncAsk, ask_id, populate_existing=True) is not None


async def test_saving_the_switch_unchanged_asks_nothing(
    client, session, users, gateway
):
    """Only a change reaches the gateway."""
    response = await client.put(
        RECORDING, json={"record": True}, headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    assert await _asks(session) == []


async def test_a_switch_the_gateway_could_not_take_waits_for_the_retry(
    client, session, users, gateway, api_app
):
    """An unreachable gateway keeps the ask, so the change is never lost."""
    await client.put(RECORDING, json={"record": False}, headers=as_user(OWNER))
    gateway.failing.add("record_switch")

    assert await _drain(session, gateway, api_app) == (True, True)
    assert await _asks(session) == [("record_switch", OWNER)]

    gateway.failing.clear()
    await _drain(session, gateway, api_app)
    assert gateway.named("record_switch") == [("record_switch", OWNER, False)]


@contextmanager
def _notified(session) -> Iterator[list[tuple]]:
    """The parameters of each `pg_notify` the session's engine sends in the block."""
    sent: list[tuple] = []

    def _record(_conn, _cursor, statement, parameters, *_args) -> None:
        """Keep the parameters of a notify."""
        if "pg_notify" in statement:
            sent.append(tuple(parameters))

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def _live_wakes(monkeypatch) -> WorkerWakes:
    """Give the sync consumer a wake registry that reports its listener as up."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(se_key_access, "worker_wakes", wakes)
    return wakes


async def test_a_failing_pass_keeps_doubling_its_wait_with_no_ceiling(
    monkeypatch,
) -> None:
    """A pass that keeps failing waits 1, 2, 4 ... s with no ceiling (Code rule 12)."""
    _live_wakes(monkeypatch)
    stop = asyncio.Event()
    waited: list[float | None] = []

    async def wait(_changed, _stop, delay) -> None:
        """Record the wait instead of sleeping it; stop after seven."""
        waited.append(delay)
        if len(waited) == 7:
            stop.set()

    monkeypatch.setattr(se_key_access, "wait_for_change", wait)
    monkeypatch.setattr(
        se_key_access, "drain_sync_asks", AsyncMock(return_value=(True, True))
    )
    await asyncio.wait_for(
        se_key_access.run_gateway_sync(
            object(), object(), object(), stop, byok_enabled=True
        ),
        2,
    )
    assert waited == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0]


@asynccontextmanager
async def _after_one_pass(
    monkeypatch, outcomes: list[tuple[bool, bool]]
) -> AsyncIterator[tuple[WorkerWakes, asyncio.Queue[None]]]:
    """Run the consumer through its first scripted pass (60 s backoff after a failure);
    yield its wakes and a queue that gets one item per later pass."""
    wakes = _live_wakes(monkeypatch)
    monkeypatch.setattr(se_key_access, "FIRST_BACKOFF_SECONDS", 60.0)
    passes: asyncio.Queue[None] = asyncio.Queue()
    scripted = iter(outcomes)

    async def drain(*_args, **_kwargs) -> tuple[bool, bool]:
        """Note the pass and report its scripted (worked, failed) outcome."""
        passes.put_nowait(None)
        return next(scripted)

    monkeypatch.setattr(se_key_access, "drain_sync_asks", drain)
    stop = asyncio.Event()
    running = asyncio.create_task(
        se_key_access.run_gateway_sync(
            object(), object(), object(), stop, byok_enabled=True
        )
    )
    try:
        await asyncio.wait_for(passes.get(), 1)
        await asyncio.sleep(0.05)
        yield wakes, passes
    finally:
        stop.set()
        await asyncio.wait_for(running, 1)


async def test_an_ask_notice_does_not_end_the_wait_a_failed_pass_rests_in(
    monkeypatch,
) -> None:
    """During a failure backoff an ask notice starts no pass, so flipping a setting
    cannot drive a management write each time while the gateway fails."""
    async with _after_one_pass(monkeypatch, [(False, True), (False, False)]) as (
        wakes,
        passes,
    ):
        wakes.receive(None, 0, QUEUE_CHANNEL, se_key_access.SYNC_SUBJECT)
        await asyncio.sleep(0.1)
        assert passes.empty()


async def test_the_reconcile_notice_ends_the_wait_a_failed_pass_rests_in(
    monkeypatch,
) -> None:
    """The reconcile's own notice cuts a long failure backoff short, so an ask a failing
    pass left drains within one reconcile period."""
    async with _after_one_pass(monkeypatch, [(False, True), (False, False)]) as (
        wakes,
        passes,
    ):
        wakes.receive(None, 0, QUEUE_CHANNEL, se_key_access.SYNC_RECONCILE_SUBJECT)
        await asyncio.wait_for(passes.get(), 1)


@pytest.mark.parametrize("subject", ["SYNC_SUBJECT", "SYNC_RECONCILE_SUBJECT"])
async def test_a_consumer_with_nothing_failing_wakes_on_either_notice(
    monkeypatch, subject: str
) -> None:
    """An idle consumer takes a pass on an ask notice, and on the reconcile's, which
    covers a lost one."""
    async with _after_one_pass(monkeypatch, [(False, False), (False, False)]) as (
        wakes,
        passes,
    ):
        wakes.receive(None, 0, QUEUE_CHANNEL, getattr(se_key_access, subject))
        await asyncio.wait_for(passes.get(), 1)


@pytest.mark.parametrize("kind", ["saved_key", "se_key", "record_switch"])
async def test_the_reconcile_wakes_the_consumer_only_while_an_ask_waits(
    session, kind: str
) -> None:
    """The `gateway-sync-asks` pass sends its own notice for a waiting ask of any kind,
    so asks a failing pass left drain within one reconcile period."""
    sessions = worker_sessions(session)
    with _notified(session) as sent:
        assert await se_key_access.wake_for_waiting_syncs(sessions) is False
    assert sent == []

    session.add(
        GatewaySyncAsk(
            kind=kind, subject="beast-prefix", gateway_id="https://gateway.test"
        )
    )
    await session.flush()
    with _notified(session) as sent:
        assert await se_key_access.wake_for_waiting_syncs(sessions) is True
    assert sent == [(QUEUE_CHANNEL, se_key_access.SYNC_RECONCILE_SUBJECT)]


BEFORE_MINTED_AT = "9a3c7e51d2f4"


async def test_list_api_keys_reports_reaches_models_from_minted_at(
    client, session, users, gateway, api_app
):
    """GET and POST report reaches_models only for minted, unreleased SE keys."""
    made_a = await _se_key(client)
    prefix_a = made_a["api_key"]["prefix"]
    assert made_a["reaches_models"] is True
    assert made_a["api_key"]["reaches_models"] is True

    gateway.failing.add("mint")
    made_b = await _se_key(client)
    prefix_b = made_b["api_key"]["prefix"]
    gateway.failing.clear()
    assert made_b["reaches_models"] is False
    assert made_b["api_key"]["reaches_models"] is False

    _switch(api_app, byok=False, lifecycle=gateway)
    made_c = await _se_key(client)
    prefix_c = made_c["api_key"]["prefix"]
    _switch(api_app, byok=True, lifecycle=gateway)
    assert made_c["reaches_models"] is False
    assert made_c["api_key"]["reaches_models"] is False

    row_a = await session.get(SeKeyAccess, prefix_a, populate_existing=True)
    row_b = await session.get(SeKeyAccess, prefix_b, populate_existing=True)
    assert (
        row_a is not None and row_a.minted_at is not None and row_a.released_at is None
    )
    assert row_b is not None and row_b.minted_at is None and row_b.released_at is None
    assert await session.get(SeKeyAccess, prefix_c, populate_existing=True) is None

    listed = (await client.get(KEYS, headers=as_user(OWNER))).json()
    assert {item["prefix"]: item["reaches_models"] for item in listed} == {
        prefix_a: True,
        prefix_b: False,
        prefix_c: False,
    }

    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    await session.commit()
    await _drain(session, gateway, api_app)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=True)
    )
    await session.commit()

    released_a = await session.get(SeKeyAccess, prefix_a, populate_existing=True)
    assert released_a is not None
    assert released_a.minted_at is not None and released_a.released_at is not None
    after = (await client.get(KEYS, headers=as_user(OWNER))).json()
    assert {item["prefix"]: item["reaches_models"] for item in after} == {
        prefix_a: False,
        prefix_b: False,
        prefix_c: False,
    }


@pytest.mark.parametrize(
    ("race", "already_minted"),
    [
        ("revoke", False),
        ("deactivate", False),
        ("revoke", True),
        ("deactivate", True),
    ],
    ids=[
        "revoke-mid-mint",
        "deactivate-mid-mint",
        "revoke-already-minted",
        "deactivate-already-minted",
    ],
)
async def test_revoke_or_deactivate_mid_mint_reports_reaches_models_false_before_drain(
    client, session, users, gateway, api_app, race: str, already_minted: bool
) -> None:
    """Mid-mint revoke or deactivation reports reaches_models=False before drain (even
    with minted_at already set) and still revokes the key in LiteLLM."""
    earlier = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)

    async def race_during_mint() -> None:
        """Revoke or deactivate the owner and mark released_at mid-mint."""
        if already_minted:
            await session.execute(
                sa.update(SeKeyAccess)
                .where(SeKeyAccess.user_id == OWNER)
                .values(minted_at=earlier)
            )
        if race == "revoke":
            await session.execute(
                sa.update(ApiKey)
                .where(ApiKey.user_id == OWNER, ApiKey.revoked_at.is_(None))
                .values(revoked_at=datetime.now(UTC))
            )
        else:
            await session.execute(
                sa.update(User).where(User.user_id == OWNER).values(is_active=False)
            )
        await session.execute(
            sa.update(SeKeyAccess)
            .where(SeKeyAccess.user_id == OWNER)
            .values(released_at=datetime.now(UTC))
        )
        await session.commit()

    gateway.during["mint"] = race_during_mint

    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]

    assert made["reaches_models"] is False
    assert made["api_key"]["reaches_models"] is False
    assert await se_key_reaches_models(session, prefix) is False
    access = await session.get(SeKeyAccess, prefix, populate_existing=True)
    # The grant keeps the stop's release (review 2026-11-21); it used to reopen it.
    assert access is not None and access.released_at is not None
    if not already_minted:
        assert access.minted_at is None
    listed_before = await list_own_keys_with_gateway_access(session, OWNER)
    if race == "revoke":
        assert listed_before == []
    else:
        assert [(row.prefix, reaches) for row, reaches in listed_before] == [
            (prefix, False)
        ]
    assert ("se_key", prefix) in set(await _asks(session))

    await _drain(session, gateway, api_app)
    assert gateway.named("revoke_se_key") == [
        ("revoke_se_key", prefix, gateway.gateway_id)
    ]
    released = await session.get(SeKeyAccess, prefix, populate_existing=True)
    assert released is not None and released.released_at is not None
    assert await se_key_reaches_models(session, prefix) is False


async def test_confirmed_key_reports_reaches_models_false_when_owner_inactive(
    client, session, users, gateway, api_app
) -> None:
    """An already-confirmed key stops reporting reaches_models=True as soon as its
    owner is deactivated, before stop_se_key drains, and drain still revokes LiteLLM."""
    made = await _se_key(client)
    prefix = made["api_key"]["prefix"]
    assert made["reaches_models"] is True
    assert await se_key_reaches_models(session, prefix) is True
    gateway.calls.clear()

    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    await session.commit()

    assert await se_key_reaches_models(session, prefix) is False
    listed_before = await list_own_keys_with_gateway_access(session, OWNER)
    assert [(row.prefix, reaches) for row, reaches in listed_before] == [
        (prefix, False)
    ]

    await _drain(session, gateway, api_app)
    assert gateway.named("revoke_se_key") == [
        ("revoke_se_key", prefix, gateway.gateway_id)
    ]
    assert await se_key_reaches_models(session, prefix) is False


async def test_se_key_minted_at_migration_backfills_confirmed_rows_only_and_round_trips(
    database_url: str,
) -> None:
    """Backfill minted_at only from matching SE gateway_call_records; unminted
    legacy rows stay NULL and report reaches_models=False."""
    created = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
    first_call = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
    fallback_created = datetime(2026, 11, 16, 15, 30, tzinfo=UTC)
    later_call = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
    released_at = datetime(2026, 11, 18, 0, 0, tzinfo=UTC)
    with temporary_migrated_database(database_url, purpose="se-key-minted-at") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        async_engine = create_async_engine(url)
        try:
            command.downgrade(config, BEFORE_MINTED_AT)
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) VALUES "
                        "('ana', 'contributor'), ('bob', 'contributor')"
                    )
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO api_keys "
                        "(prefix, user_id, salt, key_hash, created_at) VALUES "
                        "('aaaaaaaaaaaa', 'ana', 's1', 'h1', :created), "
                        "('bbbbbbbbbbbb', 'ana', 's2', 'h2', :created), "
                        "('cccccccccccc', 'ana', 's3', 'h3', :created), "
                        "('dddddddddddd', 'ana', 's4', 'h4', :created), "
                        "('eeeeeeeeeeee', 'ana', 's5', 'h5', :created), "
                        "('ffffffffffff', 'ana', 's6', 'h6', :created)"
                    ),
                    {"created": created},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO se_key_access "
                        "(prefix, user_id, gateway_id, released_at) VALUES "
                        "('aaaaaaaaaaaa', 'ana', 'https://gw.test', NULL), "
                        "('bbbbbbbbbbbb', 'ana', 'https://gw.test', NULL), "
                        "('cccccccccccc', 'ana', 'https://gw.test', NULL), "
                        "('dddddddddddd', 'ana', 'https://gw.test', :released_at), "
                        "('eeeeeeeeeeee', 'ana', 'https://gw.test', NULL), "
                        "('ffffffffffff', 'ana', 'https://gw.test', NULL)"
                    ),
                    {"released_at": released_at},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO gateway_call_records "
                        "(object_name, call_id, user_id, key_kind, se_key_prefix, "
                        "status, started_at, created_at) VALUES "
                        "('obj-b2', 'c1', 'ana', 'se', 'bbbbbbbbbbbb', "
                        "'success', :later, :later), "
                        "('obj-b1', 'c2', 'ana', 'se', 'bbbbbbbbbbbb', "
                        "'failure', :first, :first), "
                        "('obj-legacy', 'c3', 'ana', 'se', NULL, "
                        "'success', :first, :first), "
                        "('obj-rel', 'c4', 'ana', 'se', 'dddddddddddd', "
                        "'success', :first, :first), "
                        "('obj-job', 'c5', 'ana', 'job', 'eeeeeeeeeeee', "
                        "'success', :first, :first), "
                        "('obj-bob', 'c6', 'bob', 'se', 'eeeeeeeeeeee', "
                        "'success', :first, :first), "
                        "('obj-null-started', 'c7', 'ana', 'se', 'ffffffffffff', "
                        "'success', NULL, :fallback_created)"
                    ),
                    {
                        "first": first_call,
                        "later": later_call,
                        "fallback_created": fallback_created,
                    },
                )

            command.upgrade(config, "head")
            with engine.connect() as conn:
                rows = dict(
                    conn.execute(
                        sa.text("SELECT prefix, minted_at FROM se_key_access")
                    ).all()
                )
            assert rows == {
                "aaaaaaaaaaaa": None,
                "bbbbbbbbbbbb": first_call,
                "cccccccccccc": None,
                "dddddddddddd": None,
                "eeeeeeeeeeee": None,
                "ffffffffffff": fallback_created,
            }
            async with async_sessionmaker(async_engine, expire_on_commit=False)() as s:
                listed = await list_own_keys_with_gateway_access(s, "ana")
            assert {key.prefix: reaches for key, reaches in listed} == {
                "aaaaaaaaaaaa": False,
                "bbbbbbbbbbbb": True,
                "cccccccccccc": False,
                "dddddddddddd": False,
                "eeeeeeeeeeee": False,
                "ffffffffffff": True,
            }

            command.downgrade(config, BEFORE_MINTED_AT)
            with engine.connect() as conn:
                down_cols = {
                    col["name"] for col in sa.inspect(conn).get_columns("se_key_access")
                }
                kept = conn.scalar(sa.text("SELECT count(*) FROM se_key_access"))
            assert "minted_at" not in down_cols
            assert kept == 6

            command.upgrade(config, "head")
            command.check(config)
        finally:
            await async_engine.dispose()
            engine.dispose()
