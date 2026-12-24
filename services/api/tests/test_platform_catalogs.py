"""37: a public provider list is a stored row; a read takes it and a sync writes it."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ge_api.db.tables import PlatformCatalog, UserCredential
from ge_api.deps import DbSession, ModelCatalogs
from ge_api.routers import plugin_slack
from ge_api.services import capabilities, platform_catalogs
from ge_api.services.model_catalogs import StoredAccountCatalogs
from ge_api.services.platform_catalogs import (
    stored_platform_catalogs,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.model_catalogs import (
    build_model_catalog_service,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCredentialRef,
    ModelPrice,
)

_T0 = datetime(2026, 11, 19, 9, tzinfo=UTC)
_ENDPOINT = "https://openrouter.ai/api/v1"


def _catalog(at: datetime, *ids: str, price: str = "0.000002") -> ModelCatalog:
    """A live OpenRouter snapshot as the gateway builds it: every price stamped *at*."""
    models = tuple(
        CatalogModel(
            provider_model_id=model_id,
            harbor_model_name=f"openrouter/{model_id}",
            display_name=model_id,
            context_length=8192,
            input_modalities=("text",),
            output_modalities=("text",),
            supported_parameters=("tools",),
            price=ModelPrice(
                input_usd_per_token=Decimal(price),
                output_usd_per_token=Decimal(price),
                input_cache_read_usd_per_token=Decimal("0.0000002"),
                observed_at=at,
            ),
            provider="openrouter",
        )
        for model_id in ids
    )
    return ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=None,
        endpoint=_ENDPOINT,
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=at,
        fresh_until=at + timedelta(minutes=5),
        stale_until=at + timedelta(minutes=30),
        provider_total=len(models),
    )


class _Gateway:
    """The live side: answers *catalog* to a keyless read, and counts the asks."""

    def __init__(self, catalog: ModelCatalog | None = None) -> None:
        """Hold the catalog to answer with, and start with no ask seen."""
        self.catalog = catalog
        self.asked: list[FreshnessRequirement] = []

    async def list_models(self, credential, freshness):
        """Answer the held catalog, recording how fresh the read asked to be."""
        self.asked.append(freshness)
        if self.catalog is None:
            raise AssertionError("this read must not reach OpenRouter")
        return self.catalog


def _service(sessions, gateway: _Gateway):
    """The catalog service the API and worker build, with the stored row beside it."""
    return build_model_catalog_service(
        gateway,
        http_adapters={},
        stored=stored_platform_catalogs(sessions),
    )


def test_a_row_with_a_public_list_is_left_out_of_the_gateway_providers(
    monkeypatch,
) -> None:
    """The gateway listing skips each provider whose row says its list is public."""
    public = {"cheaperinference"}
    rows = {
        pid: replace(row, catalog_public=pid in public)
        for pid, row in MODEL_PROVIDERS.items()
        if pid in PLATFORM_GATEWAY_PROVIDERS
    }
    monkeypatch.setattr(
        platform_catalogs, "MODEL_PROVIDERS", {**MODEL_PROVIDERS, **rows}
    )

    assert platform_catalogs.gateway_providers() == ("openrouter", "deepseek")


@pytest.fixture
def wakes(monkeypatch) -> list[str]:
    """Each `platform_models` notice the store sends, in order."""
    sent: list[str] = []

    async def notify(session) -> None:
        """Record one notice instead of sending it."""
        del session
        sent.append("platform_models")

    monkeypatch.setattr(platform_catalogs, "notify_platform_model_pages", notify)
    return sent


def _client(proxy: object) -> LiteLlmProxyClient:
    """*proxy* as the sync's LiteLLM client; it answers the one read the sync makes."""
    return cast(LiteLlmProxyClient, proxy)


class _NoSecrets:
    """A secret store a platform-key read never opens."""

    async def get(self, ref: str) -> str:
        """Refuse: the adapter holds a platform key, so no read opens the store."""
        raise AssertionError(f"platform reads need no stored secret: {ref}")


def _openai_row(*ids: str) -> ModelCatalog:
    """A stored OpenAI snapshot of *ids*, as a sync writes it."""
    return replace(
        _catalog(_T0, *ids),
        provider=CredentialProvider.OPENAI,
        endpoint="https://api.openai.com/v1/models",
    )


class _Pool:
    """A session maker on one pool: how many connections are out, and the most there
    ever were; a session takes one at its first read, as SQLAlchemy's does."""

    def __init__(self) -> None:
        """Hold OpenRouter's row, with every connection in."""
        self.sync("invented/one", "invented/two")
        self.out = 0
        self.most = 0
        self.key: object | None = None

    def sync(self, *ids: str) -> None:
        """Store OpenRouter's row as a sync that listed *ids* writes it."""
        catalog = _catalog(_T0, *ids)
        self.row = SimpleNamespace(
            endpoint=catalog.endpoint,
            models=platform_catalogs._dump(catalog.models, _T0),
            observed_at=_T0,
        )

    def __call__(self) -> _Session:
        """A new session, which holds no connection yet."""
        return _Session(self)


class _Session:
    """A session that refuses a second statement while one runs, as asyncpg does, and
    answers from the rows it already loaded, as SQLAlchemy does."""

    def __init__(self, pool: _Pool) -> None:
        """Start on *pool* with no connection and nothing running."""
        self.pool = pool
        self.info: dict[str, object] = {}
        self.loaded: dict[object, object] = {}
        self.held = self.running = False
        self.breaks: Exception | None = None

    async def __aenter__(self) -> _Session:
        """Open the session, which takes no connection."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Close the session."""
        await self.commit()

    def in_transaction(self) -> bool:
        """Whether the session holds a connection."""
        return self.held

    async def get(
        self, table: type, key: object, *, populate_existing: bool = False
    ) -> object | None:
        """OpenRouter's row and the pool's key; every other table is empty."""
        if key in self.loaded and not populate_existing:
            return self.loaded[key]
        await self._run()
        if table is UserCredential:
            return self.pool.key
        if table is not PlatformCatalog or key != "openrouter":
            return None
        self.loaded[key] = self.pool.row
        return self.pool.row

    async def scalar(self, statement: object) -> None:
        """No stored list of a key's own."""
        del statement
        await self._run()

    async def _run(self) -> None:
        """One statement, on a connection the session takes if it holds none."""
        assert not self.running, "two statements at once on one session"
        if not self.held:
            self.held = True
            self.pool.out += 1
            self.pool.most = max(self.pool.most, self.pool.out)
        self.running = True
        try:
            await asyncio.sleep(0)
        finally:
            self.running = False
        if self.breaks is not None:
            raise self.breaks

    async def commit(self) -> None:
        """Give the connection back."""
        if self.held:
            self.held = False
            self.pool.out -= 1

    rollback = commit


async def _names(catalogs) -> list[str]:
    """The model ids of a page's read of OpenRouter's public list."""
    listed = await catalogs.catalog("openrouter")
    return [model.provider_model_id for model in listed.models]


_LISTED = ["invented/one", "invented/two"]


def _ask_a_new_route(pool: _Pool, gateway: _Gateway, handler) -> object:
    """What *handler*, a route nobody told about this rule, answers on *pool*."""
    app = FastAPI()
    app.state.sessionmaker = pool
    app.state.model_catalogs = _service(pool, gateway)
    app.get("/new")(handler)
    with TestClient(app) as client:
        answer = client.get("/new")
    assert answer.status_code == 200
    return answer.json()


def test_a_new_route_reads_the_lists_on_the_connection_it_holds() -> None:
    """STA-1547: a route that holds a connection and asks for lists side by side takes
    no second one, or as many such requests as the pool has would all wait."""
    pool = _Pool()

    async def handler(session: DbSession, catalogs: ModelCatalogs) -> list[list[str]]:
        """Read a row, then the same list twice at once, as a roster does."""
        await session.get(UserCredential, uuid4())
        return await asyncio.gather(_names(catalogs), _names(catalogs))

    assert _ask_a_new_route(pool, _Gateway(), handler) == [_LISTED, _LISTED]
    assert (pool.most, pool.out) == (1, 0)


def test_a_route_that_gave_its_connection_back_asks_the_provider_without_one() -> None:
    """A list read after the commit that precedes a provider call takes a connection
    for that read alone, so none is held while the provider answers."""
    pool = _Pool()
    held: list[int] = []

    class Provider(_Gateway):
        """OpenRouter, noting how many connections are out when it is asked."""

        async def list_models(self, credential, freshness):
            """Answer as before."""
            held.append(pool.out)
            return await super().list_models(credential, freshness)

    async def handler(session: DbSession, catalogs: ModelCatalogs) -> list[str]:
        """Give the connection back, read the stored list, then ask the provider."""
        await session.get(UserCredential, uuid4())
        await session.commit()
        listed = await _names(catalogs)
        await catalogs.catalog(
            "openrouter", freshness=FreshnessRequirement.ADMISSION_FRESH
        )
        return listed

    provider = Provider(_catalog(_T0, "invented/live"))
    assert _ask_a_new_route(pool, provider, handler) == _LISTED
    assert (held, pool.most) == ([0], 1)


@pytest.mark.parametrize("public_first", [True, False])
@pytest.mark.parametrize("holding", [True, False])
async def test_a_keys_list_and_the_public_one_take_turns_on_one_session(
    public_first: bool, holding: bool
) -> None:
    """Both stored readers share one turn per session: never two statements at once,
    and never a second connection while the other reader holds one."""
    pool = _Pool()
    session = pool()
    if holding:
        await session.get(UserCredential, uuid4())
    catalogs = platform_catalogs.catalogs_on_session(
        _service(pool, _Gateway()), pool, session
    )
    reads = [_names(catalogs), _account_read(session, uuid4())]
    await asyncio.gather(*(reads if public_first else reversed(reads)))

    assert pool.most == 1


def _account_read(session: _Session, credential_id: object):
    """A page's read of one OpenRouter key's own list on *session*."""
    return StoredAccountCatalogs(session).read(
        MODEL_PROVIDERS["openrouter"],
        cast(ModelCredentialRef, SimpleNamespace(credential_id=credential_id)),
    )


async def test_a_saved_keys_list_keeps_its_turn_for_every_statement() -> None:
    """The key's row and its list are two statements, and the public list's read,
    waiting for its turn, may start between them on no account."""
    pool = _Pool()
    pool.key = SimpleNamespace(
        credential_id=uuid4(),
        user_id="contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
    )
    session = pool()
    await session.get(UserCredential, uuid4())
    catalogs = platform_catalogs.catalogs_on_session(
        _service(pool, _Gateway()), pool, session
    )

    own, public = await asyncio.gather(
        _account_read(session, pool.key.credential_id), _names(catalogs)
    )

    assert own is not None
    assert own.reason is CatalogUnavailableReason.LISTING
    assert public == _LISTED


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("saved_key", [False, True])
async def test_a_read_that_did_not_finish_gives_its_turn_back(
    saved_key: bool, cancelled: bool
) -> None:
    """After a failed or cancelled read, the next one on the session still gets its
    turn; it would wait for ever if the turn were kept."""
    pool = _Pool()
    session = pool()
    await session.get(UserCredential, uuid4())
    catalogs = platform_catalogs.catalogs_on_session(
        _service(pool, _Gateway()), pool, session
    )
    session.breaks = None if cancelled else ConnectionError("dropped")
    reading = asyncio.create_task(
        _account_read(session, uuid4()) if saved_key else _names(catalogs)
    )
    await asyncio.sleep(0)
    assert session.running
    if cancelled:
        reading.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else ConnectionError):
        await reading
    session.breaks = None

    async with asyncio.timeout(0.5):
        assert await _names(catalogs) == _LISTED


async def test_a_list_written_during_a_request_reaches_its_next_read() -> None:
    """The request's session may still hold the row as it first read it; a later read
    serves what the row holds now, as a session of its own did."""
    pool = _Pool()
    session = pool()
    await session.get(UserCredential, uuid4())
    catalogs = platform_catalogs.catalogs_on_session(
        _service(pool, _Gateway()), pool, session
    )
    assert await _names(catalogs) == _LISTED
    pool.sync("invented/three")

    assert await _names(catalogs) == ["invented/three"]


async def test_the_start_report_reads_the_lists_on_its_own_session(monkeypatch) -> None:
    """The report's lane check holds a connection, and the lists it then reads take
    no second one."""
    pool = _Pool()
    said: list[str] = []

    async def lanes(services, session) -> list[object]:
        """No lane, after one read as the GCP Batch lane makes."""
        del services
        await session.get(UserCredential, uuid4())
        return []

    monkeypatch.setattr(capabilities, "lane_readiness", lanes)
    monkeypatch.setattr(capabilities, "lane_capabilities", lambda *_: [])
    monkeypatch.setattr(
        capabilities,
        "log_capabilities",
        lambda items: said.extend(f"{item.name} {item.state}" for item in items),
    )
    await capabilities._live_report(
        SimpleNamespace(settings=None), _service(pool, _Gateway()), pool
    )

    assert said == ["catalog:openrouter on"]
    assert (pool.most, pool.out) == (1, 0)


async def test_a_slack_answer_reads_the_lists_on_the_session_it_opened(
    monkeypatch, tmp_path
) -> None:
    """The answer runs after its request's session closed, so a launch reads the lists
    on the answer's own session."""
    pool = _Pool()
    listed: list[str] = []

    async def answer_press(session, found, press, *, project, token, launch):
        """Hold the pressed row, then launch the run again."""
        del found, press, project, token
        await session.get(UserCredential, uuid4())
        await launch(session, "event-demo", None)
        return SimpleNamespace(message=lambda text: {"text": text})

    async def launch_event(session, services, api, catalogs, name, event) -> None:
        """Read the public list, as a launch that prices its model does."""
        del session, services, api, name, event
        listed.extend(await _names(catalogs))

    async def post_reply(url, body) -> bool:
        """Post nothing."""
        del url, body
        return True

    monkeypatch.setattr(plugin_slack, "plugin", lambda *_: None)
    monkeypatch.setattr(plugin_slack, "answer_press", answer_press)
    monkeypatch.setattr(plugin_slack, "launch_event", launch_event)
    monkeypatch.setattr(plugin_slack, "post_reply", post_reply)
    batch = SimpleNamespace(project="", worker_service_account="")
    request_session = pool()
    await plugin_slack._answer(
        pool,
        SimpleNamespace(settings=SimpleNamespace(gcpbatch=batch)),
        SimpleNamespace(),
        platform_catalogs.catalogs_on_session(
            _service(pool, _Gateway()), pool, request_session
        ),
        tmp_path,
        SimpleNamespace(plugin="event-demo", response_url="", text=""),
    )

    assert listed == _LISTED
    assert (pool.most, pool.out) == (1, 0)
