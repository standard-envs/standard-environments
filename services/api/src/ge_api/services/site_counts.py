"""The public site's catalog counts, recounted after catalog writes for the landing."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import httpx
import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import SiteCounts
from ge_api.services.agent_catalog import harness_library_count
from ge_api.services.dataset_facets import rebuild_benchmark_facets
from ge_api.settings import ApiSettings

logger = logging.getLogger(__name__)

#: The channel the catalog triggers notify (migration `20261102_site_counts_notify`).
SITE_COUNTS_CHANNEL = "site_counts"
#: The one KV key `landing/worker/counts.ts` reads.
KV_KEY = "site-counts"
KV_URL = (
    "https://api.cloudflare.com/client/v4/accounts/{account}"
    "/storage/kv/namespaces/{namespace}/values/" + KV_KEY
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


class LandingKv:
    """Writes the counts to the landing's KV key with a KV-only Cloudflare token."""

    def __init__(
        self,
        account_id: str,
        namespace_id: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Keep the key's address and the token; `transport` is for tests."""
        self._url = KV_URL.format(account=account_id, namespace=namespace_id)
        self._token = token
        self._transport = transport

    async def put(self, counts: SiteCountsOut) -> None:
        """Store the counts as the Worker reads them; raises when Cloudflare refuses."""
        async with httpx.AsyncClient(transport=self._transport) as http:
            response = await http.put(
                self._url,
                content=counts.model_dump_json(),
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                },
            )
        response.raise_for_status()
        if response.json().get("success") is not True:
            raise RuntimeError(f"Cloudflare refused the counts: {response.text}")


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


async def _record_harness_count(session: AsyncSession) -> None:
    """Store the harness library's size when it changed, as a deploy does."""
    try:
        count = await asyncio.to_thread(harness_library_count)
    except Exception:
        # The row keeps the last count; the recount still runs.
        logger.warning("could not count the harness library", exc_info=True)
        return
    await session.execute(
        sa.update(SiteCounts)
        .where(SiteCounts.harnesses.is_distinct_from(count))
        .values(harnesses=count, updated_at=sa.func.now())
    )


class SiteCountsPublisher:
    """Recounts once per burst of catalog notifications and pushes changed counts."""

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

    async def _pass(self, start: bool) -> None:
        """One recount, pushed when a count moved and always on API start; then the
        marked publications' facet pairs, or all of them on a first build."""
        try:
            async with self._sessionmaker() as session:
                if start:
                    await _record_harness_count(session)
                changed = await session.scalar(sa.text("SELECT refresh_site_counts()"))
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
