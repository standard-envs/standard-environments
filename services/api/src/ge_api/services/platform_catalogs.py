"""A provider list as one stored row: a sync writes it, a read takes it."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Collection, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.session import session_turn
from ge_api.db.tables import GatewayPlatformCatalog, PlatformCatalog
from ge_api.services.live_changes import notify_platform_model_pages
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.adapters.cheaperinference_catalog import PRICE_MAX_AGE
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient, LiteLlmProxyError
from ge_core.adapters.model_catalogs import ModelCatalogService, StoredCatalog
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    FreshnessRequirement,
    ModelCatalog,
)

_MODELS: TypeAdapter[list[CatalogModel]] = TypeAdapter(list[CatalogModel])
logger = logging.getLogger(__name__)


class PlatformCatalogUnavailable(RuntimeError):
    """A provider's live list was unread or had no models; its stored row stands."""

    def __init__(
        self,
        message: str,
        failed: tuple[str, ...] = (),
        empty: tuple[str, ...] = (),
    ) -> None:
        """Keep the failed providers' ids; *empty* are those read with no models."""
        super().__init__(message)
        self.failed = failed
        self.empty = empty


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
    provider_id: str, rows: Sequence[dict[str, Any]], observed_at: datetime
) -> tuple[CatalogModel, ...] | None:
    """The models back from JSON; a price with no time of its own gets the row's.
    None, with an error logged, when the stored list no longer validates."""
    stamp = observed_at.isoformat()
    try:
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
    except (ValidationError, KeyError, TypeError) as exc:
        logger.error("%s stored list no longer validates: %s", provider_id, exc)
        return None


def _row_catalog(
    provider_id: str,
    endpoint: str,
    models: tuple[CatalogModel, ...],
    observed_at: datetime,
    fresh_until: datetime | None,
) -> ModelCatalog:
    """A stored row's models as a fresh catalog stamped with the row's time."""
    return ModelCatalog(
        provider=MODEL_PROVIDERS[provider_id].credential_provider,
        credential_id=None,
        endpoint=endpoint,
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=observed_at,
        fresh_until=fresh_until,
        stale_until=None,
        provider_total=len(models),
    )


#: Opens the session a stored list is read on.
type _OpenSession = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class StoredPlatformCatalog:
    """One provider's stored list, read per call on the session *sessions* opens."""

    def __init__(self, sessions: _OpenSession, provider_id: str) -> None:
        """Read *provider_id*'s row through *sessions*."""
        self._sessions = sessions
        self._provider_id = provider_id

    async def read(self) -> ModelCatalog | None:
        """The stored list as a fresh catalog stamped with the row's time, or None."""
        # Review (each read validates the full list; a read's cost) does not hold: Code
        # rule 13 forbids holding the list in memory, and no measured incident asks for
        # a cache or a cap here.
        async with self._sessions() as session:
            # A request's session may hold the row as an earlier read found it.
            row = await session.get(
                PlatformCatalog, self._provider_id, populate_existing=True
            )
        if row is None:
            return None
        models = _load(self._provider_id, row.models, row.observed_at)
        if models is None:
            return None
        # A display reads the row at any age; a launch takes it only while
        # `admission_snapshot` says it is under `PRICE_MAX_AGE`.
        return _row_catalog(
            self._provider_id, row.endpoint, models, row.observed_at, None
        )


async def admission_snapshot(
    session: AsyncSession, provider_id: str
) -> ModelCatalog | None:
    """*provider_id*'s stored list for a launch, fresh for `PRICE_MAX_AGE` after it was
    observed; None, with an error logged, when missing, empty, too old or invalid."""
    found = (
        await session.execute(
            sa.select(
                PlatformCatalog.endpoint,
                PlatformCatalog.models,
                PlatformCatalog.observed_at,
                sa.func.clock_timestamp(),
            ).where(PlatformCatalog.provider_id == provider_id)
        )
    ).one_or_none()
    if found is None:
        logger.error("%s has no stored list; a launch reads it live", provider_id)
        return None
    endpoint, rows, observed_at, now = found
    # Review (pre-push, c1eed801bb: a row seconds from a day old passes here, then its
    # price refuses) stands: that refusal is true when made, the next submit refetches,
    # and a margin would be a limit no incident has measured (Code rule 12).
    if now - observed_at >= PRICE_MAX_AGE:
        logger.error(
            "%s stored list is %s old; a launch reads it live",
            provider_id,
            now - observed_at,
        )
        return None
    models = _load(provider_id, rows, observed_at)
    if not models:
        if models is not None:
            logger.error("%s stored list is empty; a launch reads it live", provider_id)
        return None
    # Review (PR 2570: a new one-day cap needs an incident) does not hold: this is
    # main's 24-hour price expiry `PRICE_MAX_AGE`, a Code rule 11 deadline, not a cap.
    return _row_catalog(
        provider_id, endpoint, models, observed_at, observed_at + PRICE_MAX_AGE
    )


async def refresh_stored_catalog(
    session: AsyncSession, catalogs: ModelCatalogService, provider_id: str
) -> tuple[ModelCatalog, bool]:
    """Fetch *provider_id*'s public list with no transaction open on *session* and store
    it unless the provider refused; returns the answer and whether the row changed."""
    # The database clock stamps when the fetch is sent, so every writer orders by
    # one clock whatever its own process clock says.
    sent_at = await database_now(session)
    # Review (pre-push, 0297b35e67): committing *session* stands. The fetch needs its
    # read transaction closed either way, and neither caller has a write pending here:
    # `ModelAdmission.prime` runs before the request's first write, the sync on its own.
    await session.commit()
    # Review (stamp after the gateway's DNS and slot wait) does not hold: that
    # wait sits inside `asyncio.timeout(5)`, so a loser's list is at most 5 s
    # older and the next write replaces it; a stamp inside the gateway would
    # put a database read in ge_core.
    live = await catalogs.catalog(
        provider_id, freshness=FreshnessRequirement.ADMISSION_FRESH
    )
    if _refusal(live) is not None:
        return live, False
    # A public price takes the row's time, or `_dump` keeps it and every pass
    # reads as a change.
    live = _stamped(live, sent_at)
    changed = await store_platform_catalog(session, provider_id, live)
    if changed:
        await notify_platform_model_pages(session)
    await session.commit()
    return live, changed


def stored_platform_catalogs(
    sessions: _OpenSession,
) -> Callable[[ModelProvider], StoredCatalog]:
    """The `stored` argument of `build_model_catalog_service`, over *sessions*."""
    return lambda provider: StoredPlatformCatalog(sessions, provider.id)


def catalogs_on_session(
    catalogs: ModelCatalogService,
    sessions: async_sessionmaker[AsyncSession],
    session: AsyncSession,
) -> ModelCatalogService:
    """*catalogs* with stored lists read on the connection *session* holds, never on a
    second one (STA-1547); await a list, never start it beside a statement of yours."""

    @asynccontextmanager
    async def connected() -> AsyncIterator[AsyncSession]:
        """*session* while it holds a connection, else a short one of its own, so work
        that gave its connection back before a provider call takes none again."""
        async with session_turn(session):
            if session.in_transaction():
                yield session
                return
            async with sessions() as own:
                yield own

    return catalogs.reading_public(stored_platform_catalogs(connected))


async def _store_catalog(
    session: AsyncSession,
    catalog: ModelCatalog,
    *,
    table: type[PlatformCatalog] | type[GatewayPlatformCatalog],
    keys: dict[str, str],
    lock_scope: str,
) -> bool:
    """Replace one scoped catalog unless its stored observation is newer."""
    # Review (assert under -O) does not hold: both catalog sources stamp observed_at;
    # the assertion narrows its type.
    assert catalog.observed_at is not None
    models = _dump(catalog.models, catalog.observed_at)
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": lock_scope},
    )
    endpoint = (
        PlatformCatalog.endpoint if table is PlatformCatalog else sa.literal(None)
    )
    before = (
        await session.execute(
            sa.select(
                table.models, table.observed_at, endpoint.label("endpoint")
            ).where(*(getattr(table, key) == value for key, value in keys.items()))
        )
    ).one_or_none()
    # A fast clock blocks replacement only until database time passes its stamp;
    # no skew incident calls for an expiry or a limit.
    if before is not None and before.observed_at > catalog.observed_at:
        return False
    values: dict[str, Any] = {"models": models, "observed_at": catalog.observed_at}
    if table is PlatformCatalog:
        values["endpoint"] = catalog.endpoint
    # Review (a byte budget) does not hold: Code rule 12 requires a recorded incident,
    # and no such incident is recorded for these lists.
    await session.execute(
        insert(table)
        .values(**keys, **values)
        .on_conflict_do_update(index_elements=list(keys), set_=values)
    )
    return (
        before is None
        or before.models != models
        or (table is PlatformCatalog and before.endpoint != catalog.endpoint)
    )


async def store_platform_catalog(
    session: AsyncSession, provider_id: str, catalog: ModelCatalog
) -> bool:
    """Store a public provider's list and report whether its contents changed."""
    return await _store_catalog(
        session,
        catalog,
        table=PlatformCatalog,
        keys={"provider_id": provider_id},
        lock_scope=f"platform-catalog:{provider_id}",
    )


async def store_gateway_catalog(
    session: AsyncSession, gateway_id: str, provider_id: str, catalog: ModelCatalog
) -> bool:
    """Store a gateway's provider list and report whether its contents changed."""
    return await _store_catalog(
        session,
        catalog,
        table=GatewayPlatformCatalog,
        keys={"gateway_id": gateway_id, "provider_id": provider_id},
        lock_scope=f"gateway-platform-catalog:{gateway_id}:{provider_id}",
    )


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
    return _load(provider_id, row.models, row.observed_at)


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
    empty: list[str] = []
    for pid in catalogs.stored_provider_ids():
        if providers is not None and pid not in providers:
            continue
        async with sessions() as session:
            live, stored = await refresh_stored_catalog(session, catalogs, pid)
        if (why := _refusal(live)) is not None:
            failures[pid] = why
            if live.freshness is CatalogFreshness.FRESH:
                empty.append(pid)
            continue
        if stored:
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
            empty.append(pid)
            continue
        if await _store_gateway_changed(sessions, proxy.base_url, pid, listed):
            changed.append(pid)
    if failures:
        raise PlatformCatalogUnavailable(
            "platform catalog refresh failed -- "
            + "; ".join(f"{pid}: {why}" for pid, why in failures.items()),
            tuple(failures),
            tuple(empty),
        )
    return tuple(changed)
