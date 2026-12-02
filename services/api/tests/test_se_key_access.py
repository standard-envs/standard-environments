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














def test_the_checked_in_openapi_names_the_gateway_fields_settings_returns() -> None:
    """Clients built from `openapi.json` see what Settings sends for SE keys."""
    path = Path(__file__).resolve().parents[1] / "openapi.json"
    schemas = json.loads(path.read_text())["components"]["schemas"]

    assert {"reaches_models", "gateway_base_url"} <= set(
        schemas["ApiKeyCreated"]["properties"]
    )
    assert "reaches_models" in schemas["ApiKeyRead"]["properties"]
    assert "gateway_env" in schemas["UserCredentialRead"]["properties"]




















RECORDING = "/settings/gateway-calls"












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




BEFORE_MINTED_AT = "9a3c7e51d2f4"








