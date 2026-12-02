"""One catalog snapshot becomes one index version: what goes in and how it is stored."""

from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg
import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _classify, _member, _publication
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import visitors
from test_task_catalog_search import _admit, _catalog, community, describe

from ge_api.db.tables import CatalogSearchIndexVersion, Task
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkTask
from ge_api.services.catalog_search import (
    PUBLISHED,
    READY_CHANNEL,
    CatalogIndex,
    CatalogQuery,
    SearchScope,
    matching_task_ids,
)
from ge_api.services.catalog_search_build import (
    publish_catalog_index,
    read_catalog_into,
    task_rows,
)
from ge_api.services.task_catalog_search import (
    COMMUNITY_SUFFIX,
    CatalogFilters,
    search_catalog,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

_WORD = "sharedword"


async def _names(session, filters: CatalogFilters) -> set[str]:
    """The task names a search returns."""
    page = await search_catalog(session, filters, seed="s", limit=100, offset=0)
    return {row.task.name for row in page.rows}




















def test_every_task_column_the_index_reads_notifies() -> None:
    """Every read column notifies for a public task and for a published member."""
    read = {
        element.name
        for element in visitors.iterate(task_rows())
        if isinstance(element, sa.Column) and element.table is Task.__table__
    }
    versions = Path(__file__).parents[1] / "migrations/versions"
    public = (versions / "20261109_catalog_search.py").read_text()
    members = (versions / "20261129_catalog_search_community.py").read_text()
    assert "generated_origin" in read
    # In D1 the mark mirrors its origin, whose retained trigger still announces it.
    assert '"skill2env_task_origins",' in public
    for source in (public, members):
        assert read - {"task_id", "generated_origin"} <= {
            word.strip(' ",()\n') for word in source.split()
        }


class _Storage:
    """Stands in for the CAS, keeping digests and which were deleted."""

    def __init__(self, *, same_digest: bool = False) -> None:
        """Nothing stored yet; *same_digest* stands for byte-identical folders."""
        self.stored = 0
        self.deleted: list[str] = []
        self.same_digest = same_digest

    async def put_dir(self, source: Path):
        """Name each stored folder; the folder must be complete."""
        assert (source / "datasets.json").is_file()
        self.stored += 1
        number = 1 if self.same_digest else self.stored
        return type("Stored", (), {"digest": f"sha256:{number}"})()

    async def delete(self, digest: str) -> bool:
        """Record the deletion."""
        self.deleted.append(digest)
        return True




