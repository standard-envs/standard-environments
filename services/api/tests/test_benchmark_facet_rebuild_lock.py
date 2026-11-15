"""Two first builds of stored benchmark facets: the second waits on the rebuild lock
and stores nothing again, so the pairs and the taxonomy stamp are written once."""

from __future__ import annotations

import asyncio

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from test_benchmark_facets import _committed_catalog

from ge_api.db.tables import BenchmarkFacetPair as Pair
from ge_api.db.tables import SiteCounts
from ge_api.services.dataset_facets import rebuild_benchmark_facets
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

_PAIRS = sa.select(Pair.dataset_id, Pair.domain_key, Pair.capability_key).order_by(
    Pair.dataset_id, Pair.domain_key, Pair.capability_key
)


async def _waiting_lock(watcher: AsyncSession, pid: int, rebuild: asyncio.Task) -> str:
    """The type of lock backend *pid* waits on once it blocks, or "" when *rebuild*
    finishes without blocking."""
    waiting = sa.text("SELECT locktype FROM pg_locks WHERE pid = :pid AND NOT granted")
    while not rebuild.done():
        locktype = await watcher.scalar(waiting, {"pid": pid})
        if locktype is not None:
            return str(locktype)
        await asyncio.sleep(0.01)
    return ""


async def test_a_second_first_build_waits_on_the_lock_and_stores_once(
    isolated_engine: AsyncEngine,
) -> None:
    """While one first build is open, a second waits on the advisory lock; after the
    first commits, the second completes and the pairs and stamp are stored once."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _committed_catalog(sessions)
    async with sessions() as reset:
        built = (await reset.execute(_PAIRS)).all()
        await reset.execute(sa.delete(Pair))
        await reset.execute(sa.update(SiteCounts).values(facets_taxonomy_version=None))
        await reset.commit()
    assert built
    async with sessions() as first, sessions() as second, sessions() as watcher:
        await rebuild_benchmark_facets(first)
        pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
        rebuild = asyncio.create_task(rebuild_benchmark_facets(second))
        waited = await _waiting_lock(watcher, pid, rebuild)
        await first.commit()
        outcome = await asyncio.gather(rebuild, return_exceptions=True)
        assert waited == "advisory"
        assert outcome == [None]
        await second.commit()
    async with sessions() as reader:
        assert (await reader.execute(_PAIRS)).all() == built
        assert (
            await reader.scalar(sa.select(SiteCounts.facets_taxonomy_version))
            == TAXONOMY_REGISTRY.version
        )
