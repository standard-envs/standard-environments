"""37: a public provider list is a stored row; a read takes it and a sync writes it."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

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
    store_platform_catalog,
    stored_platform_catalogs,
)
from ge_api.testing import worker_sessions
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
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


async def test_a_store_reports_a_change_only_when_the_models_differ(session) -> None:
    """A write of an identical list later moves the row's time and sends no event."""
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


async def test_a_roster_read_answers_from_the_row_while_openrouter_raises(
    session,
) -> None:
    """The ticket's first test: a display read of the public list never fetches."""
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
    row = await session.get(PlatformCatalog, "openrouter")
    assert row is not None and len(row.models) == 1
    assert wakes == []
