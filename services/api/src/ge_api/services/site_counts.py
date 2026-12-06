"""The public site's catalog counts and cards, rewritten after catalog writes."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
import sqlalchemy as sa
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import HarnessCatalogRow, PublicBenchmarkPart, SiteCounts
from ge_api.db.tables.harness_catalog import DEPLOYMENT_CATALOG_ID
from ge_api.public_benchmark_schemas import PublicCard
from ge_api.services.dataset_facets import rebuild_benchmark_facets
from ge_api.services.public_benchmarks import CARD
from ge_api.settings import ApiSettings

logger = logging.getLogger(__name__)

#: The channel the catalog triggers notify (migrations `20261102_site_counts_notify`
#: and `20261201_public_benchmark_parts_notify`).
SITE_COUNTS_CHANNEL = "site_counts"
#: The KV key `landing/worker/counts.ts` reads.
KV_KEY = "site-counts"
#: The KV key `landing/worker/benchmarks.ts` reads.
BENCHMARKS_KV_KEY = "site-benchmarks"
KV_URL = (
    "https://api.cloudflare.com/client/v4/accounts/{account}"
    "/storage/kv/namespaces/{namespace}/values/"
)


class SiteCountsOut(BaseModel):
    """The landing's three counts; `harnesses` is null until an API start counts it."""

    benchmarks: int
    tasks: int
    harnesses: int | None
    updated_at: datetime


async def read_site_counts(session: AsyncSession) -> SiteCountsOut:
    """The stored row; the migration always creates it."""
    row = (await session.execute(sa.select(SiteCounts))).scalar_one()
    return SiteCountsOut(
        benchmarks=row.benchmarks,
        tasks=row.tasks,
        harnesses=row.harnesses,
        updated_at=row.updated_at,
    )


class BenchmarkCardOut(BaseModel):
    """One listed benchmark as the landing's catalog page shows it."""

    listing_id: UUID
    name: str
    owner: str | None
    task_count: int


class SiteBenchmarksOut(BaseModel):
    """Every card a signed-out visitor may see: the value of `site-benchmarks`."""

    cards: list[BenchmarkCardOut]


def public_cards_select() -> sa.Select[Any]:
    """The rows the page's anonymous Zero query reads: every listing's `card` part."""
    return sa.select(PublicBenchmarkPart.listing_id, PublicBenchmarkPart.content).where(
        PublicBenchmarkPart.part == CARD
    )


async def read_site_benchmarks(session: AsyncSession) -> SiteBenchmarksOut:
    """The stored cards; a part that is not a whole `PublicCard` is logged, left out."""
    cards: list[BenchmarkCardOut] = []
    for listing_id, content in (await session.execute(public_cards_select())).all():
        try:
            card = PublicCard.model_validate(content)
        except ValidationError:
            logger.warning(
                "listing %s holds a part that is not a public card", listing_id
            )
            continue
        cards.append(BenchmarkCardOut(listing_id=listing_id, **card.model_dump()))
    return SiteBenchmarksOut(cards=cards)


class LandingKv:
    """Writes the counts and the cards to the landing's KV keys with a KV-only token."""

    def __init__(
        self,
        account_id: str,
        namespace_id: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Keep the namespace's address and the token; `transport` is for tests."""
        self._url = KV_URL.format(account=account_id, namespace=namespace_id)
        self._token = token
        self._transport = transport

    async def put(self, counts: SiteCountsOut) -> None:
        """Store the counts as the Worker reads them; raises when Cloudflare refuses."""
        await self._put(KV_KEY, counts.model_dump_json())

    async def put_benchmarks(self, cards: SiteBenchmarksOut) -> None:
        """Store the cards as the catalog page reads them; raises if refused."""
        await self._put(BENCHMARKS_KV_KEY, cards.model_dump_json())

    async def _put(self, key: str, body: str) -> None:
        """PUT *body* to *key*; raises on an error answer or `success: false`."""
        async with httpx.AsyncClient(transport=self._transport) as http:
            response = await http.put(
                self._url + key,
                content=body,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                },
            )
        response.raise_for_status()
        if response.json().get("success") is not True:
            raise RuntimeError(f"Cloudflare refused {key}: {response.text}")


def landing_kv(settings: ApiSettings) -> LandingKv | None:
    """The configured KV writer, or None while any of its three settings is unset."""
    token = settings.landing_kv_token
    if not (settings.landing_kv_account_id and settings.landing_kv_namespace_id):
        return None
    if token is None or not token.get_secret_value():
        return None
    return LandingKv(
        settings.landing_kv_account_id,
        settings.landing_kv_namespace_id,
        token.get_secret_value(),
    )


async def _record_harness_count(session: AsyncSession) -> bool:
    """Recount the stored deployment catalog and retain the last count if absent."""
    catalog = (
        sa.select(
            sa.func.jsonb_array_length(HarnessCatalogRow.catalog["items"]).label(
                "harnesses"
            )
        )
        .where(HarnessCatalogRow.id == DEPLOYMENT_CATALOG_ID)
        .subquery()
    )
    return (
        await session.scalar(
            sa.update(SiteCounts)
            .where(SiteCounts.harnesses.is_distinct_from(catalog.c.harnesses))
            .values(harnesses=catalog.c.harnesses, updated_at=sa.func.now())
            .returning(SiteCounts.id)
        )
        is not None
    )


class SiteCountsPublisher:
    """Recounts once per burst of notifications; pushes changed counts and the cards."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        kv: LandingKv | None,
    ) -> None:
        """Start idle; `kv` is None where no landing key is configured."""
        self._sessionmaker = sessionmaker
        self._kv = kv
        self._task: asyncio.Task[None] | None = None
        self._again = False
        #: An API start not yet served by a pass (harness count and forced push).
        self._starting = False
        #: A push Cloudflare refused; the next pass retries it even if nothing moved.
        self._owed = False

    def start(self) -> None:
        """API start: count the harness library, recount, push once what changed."""
        self._wake(start=True)

    def receive(
        self, _connection: Any, _process_id: int, _channel: str, _payload: str
    ) -> None:
        """A catalog commit notified: recount now, or once more after this pass."""
        self._wake(start=False)

    def resync(self) -> None:
        """LISTEN reconnected, so a notice may have been lost meanwhile: run a pass."""
        self._wake(start=False)

    def _wake(self, *, start: bool) -> None:
        """Start a pass, or mark the running one to repeat once when it ends."""
        self._starting = self._starting or start
        if self._task is not None and not self._task.done():
            self._again = True
            return
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        """Repeat passes until no notification arrived during the last one."""
        while True:
            self._again = False
            start, self._starting = self._starting, False
            await self._pass(start)
            if not self._again:
                return

    async def _push_benchmarks(self) -> None:
        """Read and push the cards; a failure keeps the landing's last value."""
        if self._kv is None:
            return
        # Review finding shown invalid: skipping an unchanged list needs a held copy
        # (Code rule 13), and a part is written only when its digest changed
        # (public_benchmarks.py), so a pass is one read and one PUT, batched by _wake.
        # Every pass pushes, so a failed push needs no owed flag: the next pass retries.
        try:
            async with self._sessionmaker() as session:
                cards = await read_site_benchmarks(session)
            await self._kv.put_benchmarks(cards)
        except Exception:
            # Review finding shown invalid: a refused PUT keeps the last cards until
            # the next notification, reconnect or API start pushes again (Code rule 10,
            # as for the counts above), and Zero's complete read replaces them live.
            logger.warning("could not refresh the site benchmarks", exc_info=True)

    async def _pass(self, start: bool) -> None:
        """One recount (pushed when a count moved or on API start), then the cards, then
        marked publications' facet pairs, or all of them on a first build."""
        try:
            async with self._sessionmaker() as session:
                harnesses_changed = await _record_harness_count(session)
                changed = (
                    await session.scalar(sa.text("SELECT refresh_site_counts()"))
                    or harnesses_changed
                )
                counts = await read_site_counts(session)
                await session.commit()
            if self._kv is not None and (changed or start or self._owed):
                self._owed = True
                await self._kv.put(counts)
                self._owed = False
        except Exception:
            # Review (PR 1415): no timer retries this (Code rule 10). The landing
            # keeps its last values; the next change or API start retries the push.
            logger.warning("could not refresh the site counts", exc_info=True)
        # Review finding shown invalid: every notice starts a push because the next pass
        # is the retry for a failed PUT. A pass is one read of the card parts and one
        # PUT, batched by _wake. Skipping notices that leave the cards alone would take
        # typed notices and a flag for an owed push, to save one read and one PUT.
        await self._push_benchmarks()
        try:
            async with self._sessionmaker() as session:
                await rebuild_benchmark_facets(session)
                await session.commit()
        except Exception:
            # The marks roll back with it, and reads take those publications live until
            # the next change, reconnect or API start rebuilds them (Code rule 10).
            logger.warning("could not rebuild the benchmark facets", exc_info=True)

    async def close(self) -> None:
        """Shutdown: cancel and await a running pass so its session closes first."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
