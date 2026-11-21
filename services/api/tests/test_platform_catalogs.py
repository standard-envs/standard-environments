"""37: a public provider list is a stored row; a read takes it and a sync writes it."""

from __future__ import annotations

import asyncio
import functools
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import PlatformCatalog, UserCredential
from ge_api.services import platform_catalogs
from ge_api.services.jobs import (
    JobSubmissionRefused,
    validate_models_for_selected_credential,
)
from ge_api.services.platform_catalogs import (
    PlatformCatalogUnavailable,
    StoredPlatformCatalog,
    refresh_platform_catalogs,
    store_gateway_catalog,
    store_platform_catalog,
    stored_platform_catalogs,
)
from ge_api.testing import worker_sessions
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.model_catalogs import (
    build_model_catalog_service,
    unavailable_catalog,
)
from ge_core.adapters.provider_http_catalogs import OpenAIModelsCatalog
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelPrice,
)

_T0 = datetime(2026, 11, 19, 9, tzinfo=UTC)
_ENDPOINT = "https://openrouter.ai/api/v1"
_GATEWAY_ID = "http://127.0.0.1:4000"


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


class _SlowGateway(_Gateway):
    """A live side that says it was asked, then holds its answer until released."""

    def __init__(self, catalog: ModelCatalog) -> None:
        """Hold *catalog* to answer with, and the two events a test waits on."""
        super().__init__(catalog)
        self.asked_now = asyncio.Event()
        self.release = asyncio.Event()

    async def list_models(self, credential, freshness):
        """Say the ask went out, then answer once released."""
        self.asked_now.set()
        await self.release.wait()
        return await super().list_models(credential, freshness)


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


async def test_a_stored_snapshot_reads_back_as_the_catalog_it_was(session) -> None:
    """A roster read gets the same models, stamped with the row's own time."""
    sessions = worker_sessions(session)
    live = _catalog(_T0, "acme/alpha", "acme/beta")
    await store_platform_catalog(session, "openrouter", live)

    stored = await StoredPlatformCatalog(sessions, "openrouter").read()

    assert stored is not None
    assert stored.models == live.models
    assert stored.freshness is CatalogFreshness.FRESH
    assert stored.observed_at == _T0
    assert stored.endpoint == _ENDPOINT
    assert stored.provider_total == 2
    assert stored.fresh_until is None and stored.stale_until is None


async def test_a_read_before_the_first_sync_is_none(session) -> None:
    """No row yet: the reader says so and nothing is fetched."""
    sessions = worker_sessions(session)

    assert await StoredPlatformCatalog(sessions, "openrouter").read() is None


async def test_a_provider_id_has_no_length_cap_but_may_not_be_empty(session) -> None:
    """A 101-character id stores, since no incident justifies a cap (Code rule 12), and
    an empty id is refused, since it names no provider."""
    long_id = "p" * 101
    session.add(
        PlatformCatalog(
            provider_id=long_id, endpoint=_ENDPOINT, models=[], observed_at=_T0
        )
    )
    await session.flush()
    assert await session.get(PlatformCatalog, long_id) is not None
    session.add(
        PlatformCatalog(provider_id="", endpoint=_ENDPOINT, models=[], observed_at=_T0)
    )
    with pytest.raises(sa.exc.IntegrityError, match="provider_present"):
        await session.flush()


async def test_a_store_reports_a_change_when_the_row_is_new_or_differs(session) -> None:
    """A first write, a new endpoint or any model difference reports a change; the same
    list later only moves the row's time."""
    first = _catalog(_T0, "acme/alpha")

    assert await store_platform_catalog(session, "openrouter", first) is True
    later = _T0 + timedelta(hours=1)
    assert (
        await store_platform_catalog(
            session, "openrouter", _catalog(later, "acme/alpha")
        )
        is False
    )
    row = await session.get(PlatformCatalog, "openrouter")
    assert row is not None and row.observed_at == later
    assert (
        await store_platform_catalog(
            session, "openrouter", _catalog(later, "acme/alpha", "acme/beta")
        )
        is True
    )
    assert (
        await store_platform_catalog(
            session,
            "openrouter",
            _catalog(later, "acme/alpha", "acme/beta", price="0.000003"),
        )
        is True
    )
    assert (
        await store_platform_catalog(
            session,
            "openrouter",
            replace(
                _catalog(later, "acme/alpha", "acme/beta", price="0.000003"),
                endpoint="https://proxy.example/api/v1",
            ),
        )
        is True
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(PlatformCatalog))
        == 1
    )


async def test_an_older_snapshot_never_replaces_a_newer_one(session) -> None:
    """A slow fetch that finishes second carries an older time and leaves the row."""
    newer = _T0 + timedelta(hours=1)
    await store_platform_catalog(
        session, "openrouter", _catalog(newer, "acme/alpha", "acme/beta")
    )

    assert (
        await store_platform_catalog(session, "openrouter", _catalog(_T0, "acme/alpha"))
        is False
    )

    row = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert row is not None and row.observed_at == newer and len(row.models) == 2


async def test_two_first_writers_send_one_change_between_them(isolated_engine) -> None:
    """A second writer waits for the first's commit, then finds its models stored, so
    only the first reports a change and sends the event."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    live = _catalog(_T0, "acme/alpha")
    async with factory() as first, factory() as second:
        assert await store_platform_catalog(first, "openrouter", live) is True
        waiting = asyncio.ensure_future(
            store_platform_catalog(second, "openrouter", live)
        )
        done, _ = await asyncio.wait({waiting}, timeout=0.5)
        assert not done
        await first.commit()
        assert await asyncio.wait_for(waiting, 5) is False
        await second.commit()


async def test_a_native_launch_admits_only_what_openrouter_lists_now(session) -> None:
    """A stored row of any age shows pickers a list; a launch asks OpenRouter live, so a
    model it retired since the last sync is refused."""
    sessions = worker_sessions(session)
    await store_platform_catalog(
        session, "openrouter", _catalog(_T0, "acme/alpha", "acme/retired")
    )
    gateway = _Gateway(_catalog(_T0 + timedelta(hours=1), "acme/alpha"))
    credential = UserCredential(
        credential_id=uuid4(),
        user_id="user-openrouter",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="file:openrouter",
    )
    selected = {CredentialRole.AGENT: credential}

    served = await validate_models_for_selected_credential(
        session,
        models=["openrouter/acme/alpha"],
        selected=selected,
        catalogs=[],
        service=_service(sessions, gateway),
    )
    with pytest.raises(JobSubmissionRefused, match="acme/retired"):
        await validate_models_for_selected_credential(
            session,
            models=["openrouter/acme/retired"],
            selected=selected,
            catalogs=[],
            service=_service(sessions, gateway),
        )

    assert served["openrouter"].models[0].provider_model_id == "acme/alpha"
    assert set(gateway.asked) == {FreshnessRequirement.ADMISSION_FRESH}


async def test_a_native_launch_is_refused_while_openrouter_is_down(session) -> None:
    """The row still lists the model, but a launch asks live and is refused with
    provider_unavailable."""
    sessions = worker_sessions(session)
    await store_platform_catalog(
        session, "openrouter", _catalog(_T0, "acme/alpha", "acme/retired")
    )
    down = unavailable_catalog(
        MODEL_PROVIDERS["openrouter"],
        "openrouter",
        CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
    )
    gateway = _Gateway(down)
    credential = UserCredential(
        credential_id=uuid4(),
        user_id="user-openrouter",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="file:openrouter",
    )

    with pytest.raises(JobSubmissionRefused, match="provider_unavailable"):
        await validate_models_for_selected_credential(
            session,
            models=["openrouter/acme/retired"],
            selected={CredentialRole.AGENT: credential},
            catalogs=[],
            service=_service(sessions, gateway),
        )

    assert set(gateway.asked) == {FreshnessRequirement.ADMISSION_FRESH}
    row = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert row is not None and len(row.models) == 2


async def test_a_roster_read_answers_from_the_row_while_openrouter_raises(
    session,
) -> None:
    """A display read of the public list never fetches."""
    sessions = worker_sessions(session)
    live = _catalog(_T0, "acme/alpha")
    await store_platform_catalog(session, "openrouter", live)
    gateway = _Gateway()

    catalog = await _service(sessions, gateway).catalog("openrouter")

    assert catalog.models == live.models
    assert gateway.asked == []


async def test_a_refresh_stores_the_live_list_and_wakes_once_per_change(
    session, wakes
) -> None:
    """Fetch, store, event; the same list an hour on stores a time and sends nothing."""
    sessions = worker_sessions(session)
    gateway = _Gateway(_catalog(_T0, "acme/alpha"))
    service = _service(sessions, gateway)

    assert await refresh_platform_catalogs(sessions, service) == ("openrouter",)
    gateway.catalog = _catalog(_T0 + timedelta(hours=1), "acme/alpha")
    assert await refresh_platform_catalogs(sessions, service) == ()
    gateway.catalog = _catalog(_T0 + timedelta(hours=2), "acme/alpha", "acme/beta")
    assert await refresh_platform_catalogs(sessions, service) == ("openrouter",)

    assert wakes == ["platform_models", "platform_models"]
    assert set(gateway.asked) == {FreshnessRequirement.ADMISSION_FRESH}


async def test_a_refresh_that_changes_only_the_endpoint_reports_and_wakes(
    session, wakes
) -> None:
    """The same models behind a new endpoint is a change: it is stored and sent once."""
    sessions = worker_sessions(session)
    gateway = _Gateway(_catalog(_T0, "acme/alpha"))
    service = _service(sessions, gateway)
    assert await refresh_platform_catalogs(sessions, service) == ("openrouter",)

    moved = "https://openrouter.example/api/v1"
    gateway.catalog = replace(
        _catalog(_T0 + timedelta(hours=1), "acme/alpha"), endpoint=moved
    )

    assert await refresh_platform_catalogs(sessions, service) == ("openrouter",)
    row = await session.get(PlatformCatalog, "openrouter")
    assert row is not None and row.endpoint == moved
    assert wakes == ["platform_models", "platform_models"]


async def test_a_refresh_orders_by_the_database_clock_not_the_fetchers(
    session, wakes
) -> None:
    """A fetcher whose own clock runs behind still replaces an earlier fetch's list."""
    sessions = worker_sessions(session)
    ahead = _catalog(_T0 + timedelta(hours=1), "acme/alpha")
    behind = _catalog(_T0, "acme/alpha", "acme/beta")

    await refresh_platform_catalogs(sessions, _service(sessions, _Gateway(ahead)))
    changed = await refresh_platform_catalogs(
        sessions, _service(sessions, _Gateway(behind))
    )

    assert changed == ("openrouter",)
    row = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert row is not None and len(row.models) == 2


async def test_the_stored_time_follows_the_database_clock_when_the_process_clock_is_off(
    session, wakes, monkeypatch
) -> None:
    """A process clock a year ahead stamps nothing: the row has the database's time."""
    skewed = datetime.now(UTC) + timedelta(days=365)

    class SkewedClock(datetime):
        """A `datetime` whose `now` answers the skewed process clock."""

        @classmethod
        def now(cls, tz=None):
            """Answer the skewed time."""
            return skewed

    monkeypatch.setattr(platform_catalogs, "datetime", SkewedClock)
    sessions = worker_sessions(session)
    opened = await session.scalar(sa.select(sa.func.clock_timestamp()))

    await refresh_platform_catalogs(
        sessions, _service(sessions, _Gateway(_catalog(skewed, "acme/alpha")))
    )

    closed = await session.scalar(sa.select(sa.func.clock_timestamp()))
    row = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert row is not None and opened <= row.observed_at <= closed


async def test_a_refresh_sent_first_never_replaces_one_sent_later(
    isolated_engine, wakes
) -> None:
    """A fetch held open is stamped when it was sent, so finishing second it leaves the
    newer list, whatever either fetcher's own clock says."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    slow = _SlowGateway(_catalog(_T0 + timedelta(hours=1), "acme/alpha"))
    quick = _Gateway(_catalog(_T0, "acme/alpha", "acme/beta"))
    first = asyncio.ensure_future(
        refresh_platform_catalogs(factory, _service(factory, slow))
    )
    await asyncio.wait_for(slow.asked_now.wait(), 5)

    assert await refresh_platform_catalogs(factory, _service(factory, quick)) == (
        "openrouter",
    )
    slow.release.set()
    assert await asyncio.wait_for(first, 5) == ()

    async with factory() as check:
        row = await check.get(PlatformCatalog, "openrouter")
    assert row is not None and len(row.models) == 2
    assert wakes == ["platform_models"]


async def test_a_named_refresh_for_another_provider_never_asks_the_stored_one(
    session, wakes
) -> None:
    """A refresh named for `claude-code` leaves OpenRouter's row and fetch alone."""
    sessions = worker_sessions(session)
    gateway = _Gateway()

    assert (
        await refresh_platform_catalogs(
            sessions, _service(sessions, gateway), "claude-code"
        )
        == ()
    )

    assert gateway.asked == []
    assert await session.get(PlatformCatalog, "openrouter") is None
    assert wakes == []


async def test_a_live_list_with_no_model_fails_the_pass_and_says_why(
    session, wakes
) -> None:
    """A fresh answer that lists nothing stores nothing; the error names that, not
    the `None` an absent reason would print."""
    sessions = worker_sessions(session)
    empty = replace(_catalog(_T0, "acme/alpha"), models=(), provider_total=0)

    with pytest.raises(
        PlatformCatalogUnavailable, match="openrouter: no models listed"
    ):
        await refresh_platform_catalogs(sessions, _service(sessions, _Gateway(empty)))

    assert await session.get(PlatformCatalog, "openrouter") is None
    assert wakes == []


async def test_a_failed_fetch_leaves_the_row_and_sends_nothing(session, wakes) -> None:
    """The row stands; the reconcile's next pass retries, never a read."""
    sessions = worker_sessions(session)
    await store_platform_catalog(session, "openrouter", _catalog(_T0, "acme/alpha"))
    down = replace(
        _catalog(_T0, "acme/alpha"),
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        reason=CatalogUnavailableReason.PROVIDER_TIMEOUT,
    )
    service = _service(sessions, _Gateway(down))

    with pytest.raises(PlatformCatalogUnavailable):
        await refresh_platform_catalogs(sessions, service)

    row = await session.get(PlatformCatalog, "openrouter")
    assert row is not None and len(row.models) == 1
    assert wakes == []


async def test_the_admins_refresh_now_stores_the_live_list_and_wakes_pickers(
    client, api_app, session, users, wakes
) -> None:
    """Refresh-now fetches the public list into its row at once; no schedule row
    does."""
    from ge_api.deps import get_model_catalogs
    from ge_api.testing import as_user

    sessions = worker_sessions(session)
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.post(
            "/settings/credentials/catalogs/refresh",
            params={"provider": "openrouter"},
            headers=as_user(users["admin"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    assert response.json() == {"cleared": ["openrouter"]}
    stored = await StoredPlatformCatalog(sessions, "openrouter").read()
    assert stored is not None
    assert [m.provider_model_id for m in stored.models] == ["acme/alpha"]
    assert wakes == ["platform_models"]


async def test_the_admins_refresh_now_answers_502_and_keeps_the_row(
    client, api_app, session, users, wakes
) -> None:
    """A provider that does not answer fails the call and leaves the stored list."""
    from ge_api.deps import get_model_catalogs
    from ge_api.testing import as_user

    sessions = worker_sessions(session)
    await store_platform_catalog(session, "openrouter", _catalog(_T0, "acme/alpha"))
    down = replace(
        _catalog(_T0, "acme/alpha"),
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        reason=CatalogUnavailableReason.PROVIDER_TIMEOUT,
    )
    service = _service(sessions, _Gateway(down))
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.post(
            "/settings/credentials/catalogs/refresh",
            params={"provider": "openrouter"},
            headers=as_user(users["admin"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 502, response.text
    assert "openrouter: provider_timeout" in response.json()["detail"]
    row = await session.get(PlatformCatalog, "openrouter")
    assert row is not None and len(row.models) == 1
    assert wakes == []


_PRICED = datetime.now(UTC) - timedelta(hours=1)


def _gateway_models(provider: str, *names: str) -> tuple[CatalogModel, ...]:
    """*provider*'s gateway listing, each price stamped when the sync priced it."""
    return tuple(
        CatalogModel(
            provider_model_id=f"{provider}/{name}",
            harbor_model_name=f"openai/{provider}/{name}",
            provider=provider,
            display_name=name,
            price=ModelPrice(
                input_usd_per_token=Decimal("0.000001"),
                output_usd_per_token=Decimal("0.000002"),
                observed_at=_PRICED,
            ),
        )
        for name in names
    )


class _GatewayProxy:
    """The LiteLLM listing: each provider's models, or the error its read raises."""

    def __init__(self, listed: dict[str, tuple[CatalogModel, ...] | Exception]) -> None:
        """Hold each provider's answer, and note which providers are asked."""
        self.base_url = _GATEWAY_ID
        self.listed = listed
        self.asked: list[str] = []

    async def platform_models(self, provider):
        """Answer one provider's listing as the gateway does, noting the ask."""
        self.asked.append(provider.id)
        answer = self.listed[provider.id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _client(proxy: object) -> LiteLlmProxyClient:
    """*proxy* as the sync's LiteLLM client; it answers the one read the sync makes."""
    return cast(LiteLlmProxyClient, proxy)


async def test_gateway_lists_are_isolated_by_gateway_identity(session, wakes) -> None:
    """Two gateways sharing a database keep distinct lists for the same provider."""
    sessions = worker_sessions(session)
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    first = _GatewayProxy({"deepseek": _gateway_models("deepseek", "first")})
    second = _GatewayProxy({"deepseek": _gateway_models("deepseek", "second")})
    first.base_url = "https://gateway-one.example"
    second.base_url = "https://gateway-two.example"

    legacy = replace(
        _catalog(_T0, "legacy"),
        models=_gateway_models("deepseek", "legacy"),
        endpoint="platform-gateway",
        provider=CredentialProvider.DEEPSEEK,
    )
    await store_platform_catalog(session, "deepseek", legacy)
    await store_platform_catalog(session, "openrouter", _catalog(_T0, "public"))
    assert (
        await platform_catalogs.stored_gateway_models(
            session, "deepseek", gateway_id=first.base_url
        )
        is None
    )
    await refresh_platform_catalogs(
        sessions, service, ["deepseek"], proxy=_client(first)
    )
    await refresh_platform_catalogs(
        sessions, service, ["deepseek"], proxy=_client(second)
    )
    assert (
        await refresh_platform_catalogs(
            sessions, service, ["deepseek"], proxy=_client(first)
        )
        == ()
    )

    listed_first = await platform_catalogs.stored_gateway_models(
        session, "deepseek", gateway_id=first.base_url
    )
    listed_second = await platform_catalogs.stored_gateway_models(
        session, "deepseek", gateway_id=second.base_url
    )
    assert listed_first is not None and listed_second is not None
    assert [model.display_name for model in listed_first] == ["first"]
    assert [model.display_name for model in listed_second] == ["second"]
    assert wakes == ["platform_models", "platform_models"]
    legacy_row = await session.get(PlatformCatalog, "deepseek")
    public_row = await session.get(PlatformCatalog, "openrouter")
    assert legacy_row is not None and legacy_row.endpoint == "platform-gateway"
    assert public_row is not None and public_row.endpoint == _ENDPOINT
    assert (
        await platform_catalogs.stored_gateway_models(
            session, "deepseek", gateway_id="https://unknown.example"
        )
        is None
    )


async def test_gateway_stale_write_is_checked_within_its_own_scope(session) -> None:
    """Another gateway's newer observation cannot reject this gateway's write."""

    def snapshot(at: datetime, name: str) -> ModelCatalog:
        """A gateway answer with one named model."""
        return replace(
            _catalog(at, "unused"),
            provider=CredentialProvider.DEEPSEEK,
            endpoint="platform-gateway",
            models=_gateway_models("deepseek", name),
        )

    first, second = "https://gateway-one.example", "https://gateway-two.example"
    assert await store_gateway_catalog(
        session, second, "deepseek", snapshot(_T0 + timedelta(hours=2), "second")
    )
    assert await store_gateway_catalog(
        session, first, "deepseek", snapshot(_T0 + timedelta(hours=1), "first")
    )
    assert not await store_gateway_catalog(
        session, first, "deepseek", snapshot(_T0, "stale")
    )
    listed = await platform_catalogs.stored_gateway_models(
        session, "deepseek", gateway_id=first
    )
    assert listed is not None and [model.display_name for model in listed] == ["first"]


async def test_gateway_writers_lock_only_their_own_scope(isolated_engine) -> None:
    """Equal gateway/provider writes serialize while another gateway can write."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    catalog = replace(
        _catalog(_T0, "unused"),
        provider=CredentialProvider.DEEPSEEK,
        endpoint="platform-gateway",
        models=_gateway_models("deepseek", "first"),
    )
    async with factory() as first, factory() as other, factory() as same:
        assert await store_gateway_catalog(first, "gateway-a", "deepseek", catalog)
        assert await asyncio.wait_for(
            store_gateway_catalog(other, "gateway-b", "deepseek", catalog), 5
        )
        await same.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        with pytest.raises(sa.exc.DBAPIError) as blocked:
            await store_gateway_catalog(same, "gateway-a", "deepseek", catalog)
        assert blocked.value.orig.sqlstate == "55P03"
        await same.rollback()
        await first.commit()
        assert not await store_gateway_catalog(same, "gateway-a", "deepseek", catalog)
        await other.commit()
        await same.commit()


async def test_a_refresh_stores_each_gateway_listing_and_wakes_once_per_change(
    session, wakes
) -> None:
    """36: the gateway listing joins the same pass; the same listing an hour on stores
    a time and sends nothing, and a price keeps the time it was priced."""
    sessions = worker_sessions(session)
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    proxy = _GatewayProxy(
        {
            "cheaperinference": _gateway_models("cheaperinference", "nano"),
            "deepseek": _gateway_models("deepseek", "chat"),
        }
    )

    first = await refresh_platform_catalogs(sessions, service, proxy=_client(proxy))
    again = await refresh_platform_catalogs(sessions, service, proxy=_client(proxy))
    proxy.listed["deepseek"] = _gateway_models("deepseek", "chat", "reasoner")
    grown = await refresh_platform_catalogs(sessions, service, proxy=_client(proxy))

    assert first == ("openrouter", "cheaperinference", "deepseek")
    assert again == ()
    assert grown == ("deepseek",)
    assert wakes == ["platform_models"] * 4
    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )
    assert stored is not None and [m.price and m.price.observed_at for m in stored] == [
        _PRICED
    ]
    assert [m.availability_reason for m in stored] == [None]


async def test_a_stored_gateway_price_older_than_a_day_is_still_listed(session) -> None:
    """The roster and judge picker list a stored row as the sync marked it; launch
    refuses a price older than 24 hours when it asks the gateway live."""
    aged = _PRICED - timedelta(hours=25)
    models = tuple(
        replace(model, price=replace(model.price, observed_at=aged))
        for model in _gateway_models("cheaperinference", "nano")
        if model.price is not None
    )
    await store_gateway_catalog(
        session,
        _GATEWAY_ID,
        "cheaperinference",
        ModelCatalog(
            provider=CredentialProvider.CHEAPERINFERENCE,
            credential_id=None,
            endpoint="platform-gateway",
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=aged,
            fresh_until=None,
            stale_until=None,
            provider_total=len(models),
        ),
    )

    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )

    assert stored is not None and [m.availability_reason for m in stored] == [None]


async def test_a_refresh_stores_a_gateway_listing_whose_model_is_unavailable(
    session, wakes
) -> None:
    """A listing with an expired or unparsed price is stored with each model's reason,
    so the roster marks it unavailable and the sync neither refuses nor retries it."""
    sessions = worker_sessions(session)
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    stale, garbled = _gateway_models("cheaperinference", "stale", "garbled")
    assert stale.price is not None
    aged = _PRICED - timedelta(hours=25)
    listed = (
        replace(
            stale,
            price=replace(stale.price, observed_at=aged),
            availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
        ),
        replace(
            garbled,
            price=None,
            availability_reason=CatalogUnavailableReason.INVALID_RESPONSE,
        ),
    )
    proxy = _GatewayProxy({"cheaperinference": listed})

    changed = await refresh_platform_catalogs(
        sessions, service, ["cheaperinference"], proxy=_client(proxy)
    )

    assert changed == ("cheaperinference",)
    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )
    assert stored is not None
    assert {m.provider_model_id: m.availability_reason for m in stored} == {
        "cheaperinference/stale": CatalogUnavailableReason.CACHE_EXPIRED,
        "cheaperinference/garbled": CatalogUnavailableReason.INVALID_RESPONSE,
    }
    kept = {m.provider_model_id: m for m in stored}
    assert kept["cheaperinference/stale"].price == listed[0].price


class _SlowFirstProxy:
    """A gateway whose first read waits to be released, as a slow fetch does."""

    def __init__(self, slow: tuple[CatalogModel, ...], later: tuple[CatalogModel, ...]):
        """Hold the slow first answer, the later one and the events that order them."""
        self.base_url = _GATEWAY_ID
        self.slow, self.later = slow, later
        self.calls = 0
        self.sent = asyncio.Event()
        self.release = asyncio.Event()

    async def platform_models(self, provider):
        """Hold the first read until released; answer every later one at once."""
        del provider
        self.calls += 1
        if self.calls > 1:
            return self.later
        self.sent.set()
        await self.release.wait()
        return self.slow


async def test_a_gateway_read_sent_first_never_replaces_one_sent_after_it(
    session,
) -> None:
    """A slow read that ends last carries its send time, so it leaves the newer row."""
    sessions = worker_sessions(session)
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    proxy = _SlowFirstProxy(
        _gateway_models("cheaperinference", "old"),
        _gateway_models("cheaperinference", "new"),
    )
    ask = refresh_platform_catalogs(
        sessions,
        service,
        ["cheaperinference"],
        proxy=_client(proxy),
    )

    slow = asyncio.ensure_future(ask)
    await proxy.sent.wait()
    await refresh_platform_catalogs(
        sessions,
        service,
        ["cheaperinference"],
        proxy=_client(proxy),
    )
    proxy.release.set()
    await slow

    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )
    assert stored is not None and [m.display_name for m in stored] == ["new"]


class _BehindClock(datetime):
    """A `datetime` whose `now` is a process clock stuck at `_T0`, behind the row."""

    @classmethod
    def now(cls, tz=None):
        """The stuck reading a reader running behind would take."""
        del tz
        return _T0


async def test_a_gateway_refresh_orders_by_the_database_clock_not_the_readers(
    session, monkeypatch
) -> None:
    """A reader whose own clock runs behind still replaces an earlier gateway row."""
    sessions = worker_sessions(session)
    await store_gateway_catalog(
        session,
        _GATEWAY_ID,
        "cheaperinference",
        replace(
            _catalog(_T0 + timedelta(hours=1), "x"),
            models=_gateway_models("cheaperinference", "old"),
            endpoint="platform-gateway",
            provider=CredentialProvider("cheaperinference"),
        ),
    )
    monkeypatch.setattr(platform_catalogs, "datetime", _BehindClock)
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    proxy = _GatewayProxy(
        {"cheaperinference": _gateway_models("cheaperinference", "new")}
    )

    changed = await refresh_platform_catalogs(
        sessions, service, ["cheaperinference"], proxy=_client(proxy)
    )

    assert changed == ("cheaperinference",)
    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )
    assert stored is not None and [m.display_name for m in stored] == ["new"]


async def test_a_failed_gateway_read_keeps_its_row_and_the_others_still_store(
    session, wakes
) -> None:
    """36: one provider's failed `/model/info` read leaves its stored row, names it,
    and does not stop the other providers' rows from being stored."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError

    sessions = worker_sessions(session)
    await store_gateway_catalog(
        session,
        _GATEWAY_ID,
        "deepseek",
        replace(
            _catalog(_T0, "x"),
            models=_gateway_models("deepseek", "kept"),
            endpoint="platform-gateway",
            provider=CredentialProvider("deepseek"),
        ),
    )
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    proxy = _GatewayProxy(
        {
            "cheaperinference": _gateway_models("cheaperinference", "nano"),
            "deepseek": LiteLlmProxyError("gateway down"),
        }
    )

    with pytest.raises(
        PlatformCatalogUnavailable, match="deepseek: gateway down"
    ) as failed:
        await refresh_platform_catalogs(sessions, service, proxy=_client(proxy))

    assert failed.value.failed == ("deepseek",)
    kept = await platform_catalogs.stored_gateway_models(
        session, "deepseek", gateway_id=_GATEWAY_ID
    )
    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )
    assert kept is not None and [m.display_name for m in kept] == ["kept"]
    assert stored is not None and [m.display_name for m in stored] == ["nano"]
    assert wakes == ["platform_models", "platform_models"]


async def test_a_gateway_that_lists_no_models_keeps_the_stored_row_and_fails(
    session, wakes
) -> None:
    """36 review: a gateway with no models for a provider (a local one on the shared
    database) fails its read and leaves the hosted row, as an empty public list does."""
    sessions = worker_sessions(session)
    await store_gateway_catalog(
        session,
        _GATEWAY_ID,
        "deepseek",
        replace(
            _catalog(_T0, "x"),
            models=_gateway_models("deepseek", "kept"),
            endpoint="platform-gateway",
            provider=CredentialProvider("deepseek"),
        ),
    )
    service = _service(sessions, _Gateway(_catalog(_T0, "acme/alpha")))
    proxy = _GatewayProxy(
        {
            "cheaperinference": _gateway_models("cheaperinference", "nano"),
            "deepseek": (),
        }
    )

    with pytest.raises(
        PlatformCatalogUnavailable, match="deepseek: no models listed"
    ) as failed:
        await refresh_platform_catalogs(sessions, service, proxy=_client(proxy))

    assert failed.value.failed == ("deepseek",)
    kept = await platform_catalogs.stored_gateway_models(
        session, "deepseek", gateway_id=_GATEWAY_ID
    )
    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )
    assert kept is not None and [m.display_name for m in kept] == ["kept"]
    assert stored is not None and [m.display_name for m in stored] == ["nano"]
    assert wakes == ["platform_models", "platform_models"]


async def test_the_admins_refresh_now_stores_a_gateway_providers_listing(
    client, api_app, session, users, wakes
) -> None:
    """36: Refresh-now for `cheaperinference` reads the gateway into its row and names
    it in `cleared`, though it has no cache, and is not refused with the 409."""
    import dataclasses

    from ge_api.deps import get_model_catalogs
    from ge_api.testing import as_user

    sessions = worker_sessions(session)
    proxy = _GatewayProxy(
        {"cheaperinference": _gateway_models("cheaperinference", "nano")}
    )
    service = _service(sessions, _Gateway())
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    api_app.state.services = dataclasses.replace(
        api_app.state.services, litellm_proxy=proxy
    )
    try:
        response = await client.post(
            "/settings/credentials/catalogs/refresh",
            params={"provider": "cheaperinference"},
            headers=as_user(users["admin"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    assert response.json() == {"cleared": ["cheaperinference"]}
    assert proxy.asked == ["cheaperinference"]
    stored = await platform_catalogs.stored_gateway_models(
        session, "cheaperinference", gateway_id=_GATEWAY_ID
    )
    assert stored is not None and [m.display_name for m in stored] == ["nano"]
    assert wakes == ["platform_models"]


async def test_the_admins_refresh_of_a_gateway_provider_with_no_gateway_answers_502(
    client, api_app, session, users, wakes
) -> None:
    """36: Refresh-now for `deepseek` where no LiteLLM gateway is wired asks nothing, so
    it answers 502 naming the missing gateway, not a 200 that read nothing."""
    import dataclasses

    from ge_api.deps import get_model_catalogs
    from ge_api.testing import as_user

    sessions = worker_sessions(session)
    service = _service(sessions, _Gateway())
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    api_app.state.services = dataclasses.replace(
        api_app.state.services, litellm_proxy=None
    )
    try:
        response = await client.post(
            "/settings/credentials/catalogs/refresh",
            params={"provider": "deepseek"},
            headers=as_user(users["admin"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 502, response.text
    assert "deepseek: no LiteLLM gateway is configured" in response.text
    assert (
        await platform_catalogs.stored_gateway_models(
            session, "deepseek", gateway_id=_GATEWAY_ID
        )
        is None
    )
    assert wakes == []


class _NoSecrets:
    """A secret store a platform-key read never opens."""

    async def get(self, ref: str) -> str:
        """Refuse: the adapter holds a platform key, so no read opens the store."""
        raise AssertionError(f"platform reads need no stored secret: {ref}")


def _openai_service(sessions, asked: list[str], *, listed: str):
    """The real OpenAI adapter with a platform key and a stored row, over a fake
    provider that lists *listed* and records each ask."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the ask and list the one model."""
        asked.append(str(request.url))
        body = {"object": "list", "data": [{"id": listed}]}
        return httpx.Response(200, json=body)

    adapter = functools.partial(
        OpenAIModelsCatalog,
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    return build_model_catalog_service(
        _Gateway(),
        secret_store=_NoSecrets(),
        http_adapters={"openai": adapter},
        catalog_keys={CredentialProvider.OPENAI: "sk-platform-key"},
        stored=stored_platform_catalogs(sessions),
    )


def _openai_row(*ids: str) -> ModelCatalog:
    """A stored OpenAI snapshot of *ids*, as a sync writes it."""
    return replace(
        _catalog(_T0, *ids),
        provider=CredentialProvider.OPENAI,
        endpoint="https://api.openai.com/v1/models",
    )


async def test_a_platform_key_page_read_takes_the_stored_row_and_asks_no_one(
    session,
) -> None:
    """A platform-keyed provider's page read is its stored row, so a list a sync
    replaced shows at once and the provider is not asked."""
    sessions = worker_sessions(session)
    asked: list[str] = []
    service = _openai_service(sessions, asked, listed="gpt-5.4")
    await store_platform_catalog(session, "openai", _openai_row("gpt-5.5"))

    served = await service.catalog(
        "openai", freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert ([m.provider_model_id for m in served.models], asked) == (["gpt-5.5"], [])


async def test_a_refresh_stores_a_platform_keyed_providers_live_list(
    session, wakes
) -> None:
    """A sync fetches a platform-keyed provider live and stores it, so an admin's
    Refresh reaches every page read."""
    sessions = worker_sessions(session)
    asked: list[str] = []
    service = _openai_service(sessions, asked, listed="gpt-5.5")
    await store_platform_catalog(session, "openai", _openai_row("gpt-5.4"))

    changed = await refresh_platform_catalogs(sessions, service, ["openai"])
    served = await service.catalog(
        "openai", freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert (changed, [m.provider_model_id for m in served.models], len(asked)) == (
        ("openai",),
        ["gpt-5.5"],
        1,
    )


async def test_the_admins_refresh_now_names_a_platform_keyed_provider_it_stored(
    client, api_app, session, users, wakes
) -> None:
    """The HTTP adapters keep no cache to clear, so Refresh acknowledges the
    stored list it replaced, and 409 stays for a provider with neither."""
    from ge_api.deps import get_model_catalogs
    from ge_api.testing import as_user

    sessions = worker_sessions(session)
    service = _openai_service(sessions, [], listed="gpt-5.5")
    await store_platform_catalog(session, "openai", _openai_row("gpt-5.4"))
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.post(
            "/settings/credentials/catalogs/refresh",
            params={"provider": "openai"},
            headers=as_user(users["admin"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    stored = await StoredPlatformCatalog(sessions, "openai").read()
    assert response.status_code == 200, response.text
    assert response.json() == {"cleared": ["openai"]}
    assert stored is not None
    assert [m.provider_model_id for m in stored.models] == ["gpt-5.5"]
    assert wakes == ["platform_models"]
