"""Two first builds of stored benchmark facets: the second waits on the rebuild lock
and stores nothing again, so the pairs and the taxonomy stamp are written once."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from test_benchmark_facets import _committed_catalog, _pair_ids

from ge_api.db.tables import BenchmarkFacetPair as Pair
from ge_api.db.tables import SiteCounts
from ge_api.services.dataset_facets import rebuild_benchmark_facets
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

_PAIRS = sa.select(Pair.dataset_id, Pair.domain_key, Pair.capability_key).order_by(
    Pair.dataset_id, Pair.domain_key, Pair.capability_key
)


async def test_a_second_first_build_waits_on_the_lock_and_stores_once(
    isolated_engine: AsyncEngine,
) -> None:
    """While one first build is open, a second times out on the advisory lock; after
    the first commits, the second completes and the pairs and stamp are stored once."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _committed_catalog(sessions)
    async with sessions() as reset:
        built = (await reset.execute(_PAIRS)).all()
        await reset.execute(sa.delete(Pair))
        await reset.execute(sa.update(SiteCounts).values(facets_taxonomy_version=None))
        await reset.commit()
    assert built
    async with sessions() as first, sessions() as second:
        await rebuild_benchmark_facets(first)
        await second.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
        with pytest.raises(DBAPIError) as waited:
            await rebuild_benchmark_facets(second)
        await second.rollback()
        assert "pg_advisory_xact_lock" in str(waited.value.statement)
        await first.commit()
        async with sessions() as reader:
            stored = await _pair_ids(reader)
        await rebuild_benchmark_facets(second)
        await second.commit()
    async with sessions() as reader:
        assert await _pair_ids(reader) == stored
        assert (await reader.execute(_PAIRS)).all() == built
        assert (
            await reader.scalar(sa.select(SiteCounts.facets_taxonomy_version))
            == TAXONOMY_REGISTRY.version
        )
