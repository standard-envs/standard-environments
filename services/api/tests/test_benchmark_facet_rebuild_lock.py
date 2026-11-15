"""Stored benchmark facets under concurrency: a second first build waits on the rebuild
lock and stores once; writers adding marks and rebuilds deleting them never wait."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from test_benchmark_facets import (
    _capability_of,
    _committed_catalog,
    _live_statement,
    _pair_ids,
)

from ge_api.db.tables import BenchmarkFacetPair as Pair
from ge_api.db.tables import BenchmarkFacetStale as Stale
from ge_api.db.tables import SiteCounts
from ge_api.services.dataset_facets import benchmark_facets, rebuild_benchmark_facets
from ge_api.services.dataset_filters import PublicationFilters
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


async def _committed_marks(engine: AsyncEngine, dataset_id: UUID) -> int:
    """How many committed marks name *dataset_id*."""
    async with engine.connect() as connection:
        count = await connection.scalar(
            sa.select(sa.func.count())
            .select_from(Stale)
            .where(Stale.dataset_id == dataset_id)
        )
    assert count is not None
    return count


async def test_a_writer_relying_on_a_mark_and_a_rebuild_never_wait_on_each_other(
    isolated_engine,
) -> None:
    """A writer that adds no mark holds the one it relies on until it commits, and
    a writer meeting a mark a rebuild is deleting adds its own; neither waits."""
    dataset_id = uuid4()
    mark = sa.select(sa.func.mark_benchmark_facets_stale([dataset_id]))
    async with isolated_engine.begin() as connection:
        await connection.execute(
            sa.update(SiteCounts).values(
                facets_taxonomy_version=TAXONOMY_REGISTRY.version
            )
        )
        await connection.execute(mark)
    rebuilds = async_sessionmaker(isolated_engine)
    async with isolated_engine.connect() as writer:
        await writer.begin()
        await writer.execute(mark)
        async with rebuilds() as rebuild:
            await asyncio.wait_for(rebuild_benchmark_facets(rebuild), 10)
            await rebuild.commit()
        assert await _committed_marks(isolated_engine, dataset_id) == 1
        await writer.commit()
    async with rebuilds() as rebuild:
        await rebuild_benchmark_facets(rebuild)
        await rebuild.commit()
    assert await _committed_marks(isolated_engine, dataset_id) == 0

    async with isolated_engine.begin() as connection:
        await connection.execute(mark)
    async with rebuilds() as rebuild:
        await rebuild_benchmark_facets(rebuild)
        async with isolated_engine.begin() as writer:
            await asyncio.wait_for(writer.execute(mark), 10)
        await rebuild.commit()
    assert await _committed_marks(isolated_engine, dataset_id) == 1


async def test_two_first_writers_to_a_publication_each_add_a_mark_and_neither_waits(
    isolated_engine,
) -> None:
    """Two open transactions making a publication's first facet writes each add a mark
    and neither waits; one rebuild deletes both, and the pairs match a live read."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    dataset_id, tasks = await _committed_catalog(sessions)
    terms = ("coding_software_maintenance", "research_information_retrieval")
    async with isolated_engine.connect() as first, isolated_engine.connect() as second:
        for writer, task, term in zip((first, second), tasks, terms, strict=True):
            await writer.begin()
            await writer.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            await writer.execute(_capability_of(task).values(term_key=term))
        await first.commit()
        await second.commit()
    assert await _committed_marks(isolated_engine, dataset_id) == 2
    async with sessions() as reader:
        live = await _live_statement(None, reader, PublicationFilters())
        assert await benchmark_facets(None, reader, PublicationFilters()) == live
        await rebuild_benchmark_facets(reader)
        await reader.commit()
    assert await _committed_marks(isolated_engine, dataset_id) == 0
    async with sessions() as after:
        stored = await benchmark_facets(None, after, PublicationFilters())
        assert stored == await _live_statement(None, after, PublicationFilters())
