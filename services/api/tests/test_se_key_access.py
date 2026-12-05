"""One SE key reaching every saved API key: a saved key reaches LiteLLM on its first
call, and each later edit or SE key stop reaches it through a gateway-sync ask."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    GatewaySyncAsk,
)
from ge_api.services import se_key_access
from ge_api.services.se_key_access import (
    drain_sync_asks,
)
from ge_api.services.worker_wakes import QUEUE_CHANNEL, WorkerWakes
from ge_api.testing import as_user
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.models.saved_key_routes import saved_key_credential_name

KEYS = "/settings/api-keys"
SAVED = "/settings/credentials"
PUBLIC = "https://gateway.example"
OWNER = "dev-contributor"
OTHER = "dev-admin"
ANTHROPIC_KEY = "sk-ant-api03-one-se-key-A9x_Kd3Qw8Ex2m"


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


def test_the_checked_in_openapi_names_the_gateway_fields_settings_returns() -> None:
    """Clients built from `openapi.json` see what Settings sends for SE keys."""
    path = Path(__file__).resolve().parents[1] / "openapi.json"
    schemas = json.loads(path.read_text())["components"]["schemas"]

    assert {"reaches_models", "gateway_base_url"} <= set(
        schemas["ApiKeyCreated"]["properties"]
    )
    assert "reaches_models" in schemas["ApiKeyRead"]["properties"]
    assert "gateway_env" in schemas["UserCredentialRead"]["properties"]


def _live_wakes(monkeypatch) -> WorkerWakes:
    """Give the sync consumer a wake registry that reports its listener as up."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(se_key_access, "worker_wakes", wakes)
    return wakes


async def test_the_se_key_ask_runs_the_stop_adapter_and_clears_its_asks(
    monkeypatch,
) -> None:
    """A `se_key` ask runs the stop adapter, then deletes its asks."""
    stop = AsyncMock()
    monkeypatch.setattr(se_key_access, "stop_se_key", stop)
    rows = [("se_key", "se-prefix", "https://gateway.test", [7])]

    class _Result:
        """Rows of the asked group."""

        def all(self) -> list[tuple]:
            """The single gateway-sync group."""
            return rows

    class _Session:
        """One pass's session: the asked select, then the ask delete."""

        def __init__(self) -> None:
            """No statement yet."""
            self.statements: list[object] = []
            self.commits = 0

        async def execute(self, statement) -> _Result:  # noqa: ANN001
            """Answer the asked select, and the delete with no rows."""
            self.statements.append(statement)
            if isinstance(statement, sa.sql.dml.Delete):
                return _Result()
            return _Result()

        async def commit(self) -> None:
            """End the pass's transaction."""
            self.commits += 1

    made: list[_Session] = []

    @asynccontextmanager
    async def sessions() -> AsyncIterator[_Session]:
        """One fake session per pass, as the worker opens them."""
        made.append(_Session())
        yield made[-1]

    lifecycle = object()
    asked, failed = await drain_sync_asks(
        sessions, lifecycle, object(), byok_enabled=False
    )
    assert (asked, failed) == (True, False)
    stop.assert_awaited_once()
    assert stop.await_args.args[1] is lifecycle
    endpoint, subject, gateway_id = stop.await_args.args[1:]
    assert subject == "se-prefix"
    assert gateway_id == "https://gateway.test"
    deletes = [
        statement
        for session_ in made
        for statement in session_.statements
        if isinstance(statement, sa.sql.dml.Delete)
    ]
    assert len(deletes) == 1
    assert deletes[0].table.name == "gateway_sync_asks"
    assert [7] in deletes[0].compile().params.values()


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
