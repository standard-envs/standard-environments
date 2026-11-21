"""A provider list as one stored row: a sync writes it, a read takes it."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from pydantic import TypeAdapter
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables import GatewayPlatformCatalog, PlatformCatalog
from ge_api.services.live_changes import notify_platform_model_pages
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError
from ge_core.adapters.model_catalogs import ModelCatalogService, StoredCatalog
from ge_core.models.credential import CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    FreshnessRequirement,
    ModelCatalog,
)

_MODELS = TypeAdapter(list[CatalogModel])


class PlatformCatalogUnavailable(RuntimeError):
    """A provider's live list could not be read; its stored row stands."""

    def __init__(self, message: str, failed: tuple[str, ...] = ()) -> None:
        """Keep the failed providers' ids, so a retry can ask for only those."""
        super().__init__(message)
        self.failed = failed


def _dump(
    models: Sequence[CatalogModel], observed_at: datetime
) -> list[dict[str, Any]]:
    """The models as JSON; a price keeps its own time only when it is not the row's."""
    rows: list[dict[str, Any]] = _MODELS.dump_python(list(models), mode="json")
    for model, row in zip(models, rows, strict=True):
        if model.price is not None and model.price.observed_at == observed_at:
            del row["price"]["observed_at"]
    return rows


def _load(
    rows: Sequence[dict[str, Any]], observed_at: datetime
) -> tuple[CatalogModel, ...]:
    """The models back from JSON; a price with no time of its own gets the row's."""
    stamp = observed_at.isoformat()
    return tuple(
        _MODELS.validate_python(
            [
                {
                    **row,
                    "price": None
                    if row["price"] is None
                    else {"observed_at": stamp, **row["price"]},
                }
                for row in rows
            ]
        )
    )


class StoredPlatformCatalog:
    """One provider's stored list, read through its own short session per call."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], provider_id: str
    ) -> None:
        """Read *provider_id*'s row through *sessions*."""
        self._sessions = sessions
        self._provider_id = provider_id

    async def read(self) -> ModelCatalog | None:
        """The stored list as a fresh catalog stamped with the row's time, or None."""
        # Review (each read validates the full list; a read's cost) does not hold: Code
        # rule 13 forbids holding the list in memory, and no measured incident asks for
        # a cache or a cap here.
        async with self._sessions() as session:
            row = await session.get(PlatformCatalog, self._provider_id)
        if row is None:
            return None
        models = _load(row.models, row.observed_at)
        return ModelCatalog(
            provider=MODEL_PROVIDERS[self._provider_id].credential_provider,
            credential_id=None,
            endpoint=row.endpoint,
            # An old row reads FRESH; whether a stored price expires is a deferred
            # design call, and admission reads live (ADMISSION_FRESH) either way.
            freshness=CatalogFreshness.FRESH,
            models=models,
            observed_at=row.observed_at,
            fresh_until=None,
            stale_until=None,
            provider_total=len(models),
        )


def stored_platform_catalogs(
    sessions: async_sessionmaker[AsyncSession],
) -> Callable[[ModelProvider], StoredCatalog]:
    """The `stored` argument of `build_model_catalog_service`, over *sessions*."""
    return lambda provider: StoredPlatformCatalog(sessions, provider.id)


async def store_platform_catalog(
    session: AsyncSession, provider_id: str, catalog: ModelCatalog
) -> bool:
    """Replace *provider_id*'s row with *catalog* unless the row is newer; whether the
    row was new or its endpoint or models changed."""
    # Review (an assert under -O) does not hold: both sources of a stored list, the
    # public gateway and the LiteLLM read, stamp `observed_at`; this narrows the type.
    assert catalog.observed_at is not None
    models = _dump(catalog.models, catalog.observed_at)
    # One writer per provider until commit, so the read below is the row it replaces.
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"platform-catalog:{provider_id}"},
    )
    before = (
        await session.execute(
            sa.select(
                PlatformCatalog.endpoint,
                PlatformCatalog.models,
                PlatformCatalog.observed_at,
            ).where(PlatformCatalog.provider_id == provider_id)
        )
    ).one_or_none()
    # Review (an older row stamped by a fast host clock blocks refreshes) does not hold:
    # it refuses only while database time is behind that stamp, and no skew incident is
    # recorded; the next start pass or admin Refresh past it replaces the row.
    if before is not None and before.observed_at > catalog.observed_at:
        return False
    values = {
        "endpoint": catalog.endpoint,
        "models": models,
        "observed_at": catalog.observed_at,
    }
    # Review (no byte budget on the stored list) does not hold: a cap needs a recorded
    # incident (Code rule 12) and none exists; the per-row bounds are ticket 169's, the
    # endpoint is Harbor's provider table, and the next fetch replaces a bad body.
    await session.execute(
        insert(PlatformCatalog)
        .values(provider_id=provider_id, **values)
        .on_conflict_do_update(index_elements=["provider_id"], set_=values)
    )
    return before is None or (before.endpoint, before.models) != (
        catalog.endpoint,
        models,
    )


async def store_gateway_catalog(
    session: AsyncSession, gateway_id: str, provider_id: str, catalog: ModelCatalog
) -> bool:
    """Replace one gateway's provider list unless a newer observation exists."""
    assert catalog.observed_at is not None
    models = _dump(catalog.models, catalog.observed_at)
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"gateway-platform-catalog:{gateway_id}:{provider_id}"},
    )
    before = (
        await session.execute(
            sa.select(GatewayPlatformCatalog.models, GatewayPlatformCatalog.observed_at)
            .where(GatewayPlatformCatalog.gateway_id == gateway_id)
            .where(GatewayPlatformCatalog.provider_id == provider_id)
        )
    ).one_or_none()
    if before is not None and before.observed_at > catalog.observed_at:
        return False
    values = {"models": models, "observed_at": catalog.observed_at}
    await session.execute(
        insert(GatewayPlatformCatalog)
        .values(gateway_id=gateway_id, provider_id=provider_id, **values)
        .on_conflict_do_update(
            index_elements=["gateway_id", "provider_id"], set_=values
        )
    )
    return before is None or before.models != models


async def stored_gateway_models(
    session: AsyncSession, provider_id: str, *, gateway_id: str
) -> tuple[CatalogModel, ...] | None:
    """One gateway's provider models as last synced, or None before its first sync."""
    row = (
        await session.execute(
            sa.select(GatewayPlatformCatalog.models, GatewayPlatformCatalog.observed_at)
            .where(GatewayPlatformCatalog.gateway_id == gateway_id)
            .where(GatewayPlatformCatalog.provider_id == provider_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return _load(row.models, row.observed_at)


def gateway_providers() -> tuple[str, ...]:
    """The platform gateway providers whose list is the gateway's, not a public one."""
    return tuple(
        pid
        for pid in PLATFORM_GATEWAY_PROVIDERS
        if not MODEL_PROVIDERS[pid].catalog_public
    )


async def _database_now(sessions: async_sessionmaker[AsyncSession]) -> datetime:
    """The database clock, the one every writer stamps by whatever its own says."""
    async with sessions() as session:
        return await database_now(session)


def _stamped(catalog: ModelCatalog, at: datetime) -> ModelCatalog:
    """*catalog* as observed at *at*, every price stamped with the row's time."""
    models = tuple(
        model
        if model.price is None
        else replace(model, price=replace(model.price, observed_at=at))
        for model in catalog.models
    )
    return replace(catalog, observed_at=at, models=models)


async def _gateway_catalog(
    proxy: LiteLlmProxyClient, provider_id: str, sent_at: datetime
) -> ModelCatalog:
    """One gateway provider's listed models, stamped *sent_at* as its read is sent."""
    models = await proxy.platform_models(PLATFORM_GATEWAY_PROVIDERS[provider_id])
    return ModelCatalog(
        provider=CredentialProvider(provider_id),
        credential_id=None,
        endpoint="platform-gateway",
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=sent_at,
        fresh_until=None,
        stale_until=None,
        provider_total=len(models),
    )


def _refusal(catalog: ModelCatalog) -> str | None:
    """Why *catalog* may not replace a stored row (not fresh, or no models), or None."""
    # Review (an empty listing replaces the row) does not hold: an empty gateway
    # response fails the list and keeps that gateway's previous good row.
    if catalog.freshness is not CatalogFreshness.FRESH or not catalog.models:
        return f"{catalog.reason or 'no models listed'}"
    return None


async def _store_changed(
    sessions: async_sessionmaker[AsyncSession], provider_id: str, catalog: ModelCatalog
) -> bool:
    """Store *catalog* in its own commit and send `platform_models` if it changed."""
    async with sessions() as session:
        changed = await store_platform_catalog(session, provider_id, catalog)
        if changed:
            await notify_platform_model_pages(session)
        await session.commit()
    return changed


async def _store_gateway_changed(
    sessions: async_sessionmaker[AsyncSession],
    gateway_id: str,
    provider_id: str,
    catalog: ModelCatalog,
) -> bool:
    """Store one gateway's list and notify open model pickers if it changed."""
    async with sessions() as session:
        changed = await store_gateway_catalog(session, gateway_id, provider_id, catalog)
        if changed:
            await notify_platform_model_pages(session)
        await session.commit()
    return changed


async def refresh_platform_catalogs(
    sessions: async_sessionmaker[AsyncSession],
    catalogs: ModelCatalogService,
    providers: Collection[str] | None = None,
    *,
    proxy: LiteLlmProxyClient | None = None,
) -> tuple[str, ...]:
    """Fetch the lists of *providers* (all when None), the gateway's with *proxy*, into
    rows; a change sends `platform_models`; a failed fetch keeps its row and fails."""
    changed: list[str] = []
    failures: dict[str, str] = {}
    for pid in catalogs.stored_provider_ids():
        if providers is not None and pid not in providers:
            continue
        # The database clock stamps when the fetch is sent, so every writer orders by
        # one clock whatever its own process clock says.
        sent_at = await _database_now(sessions)
        # Review (stamp after the gateway's DNS and slot wait) does not hold: that
        # wait sits inside `asyncio.timeout(5)`, so a loser's list is at most 5 s
        # older and the next write replaces it; a stamp inside the gateway would
        # put a database read in ge_core.
        live = await catalogs.catalog(
            pid, freshness=FreshnessRequirement.ADMISSION_FRESH
        )
        if (why := _refusal(live)) is not None:
            failures[pid] = why
            continue
        # A public price takes the row's time, or `_dump` keeps it and every pass
        # reads as a change.
        live = _stamped(live, sent_at)
        if await _store_changed(sessions, pid, live):
            changed.append(pid)
    for pid in gateway_providers():
        if providers is not None and pid not in providers:
            continue
        if proxy is None:
            # Review (an all-catalog refresh succeeds with no gateway) does not hold:
            # with no LiteLLM there is no listing to refresh, and failing would back
            # the start pass off forever; a named gateway provider still fails.
            if providers is not None:
                failures[pid] = "no LiteLLM gateway is configured"
            continue
        try:
            listed = await _gateway_catalog(proxy, pid, await _database_now(sessions))
        except LiteLlmProxyError as exc:
            failures[pid] = str(exc)
            continue
        if (why := _refusal(listed)) is not None:
            failures[pid] = why
            continue
        if await _store_gateway_changed(sessions, proxy.base_url, pid, listed):
            changed.append(pid)
    if failures:
        raise PlatformCatalogUnavailable(
            "platform catalog refresh failed -- "
            + "; ".join(f"{pid}: {why}" for pid, why in failures.items()),
            tuple(failures),
        )
    return tuple(changed)
