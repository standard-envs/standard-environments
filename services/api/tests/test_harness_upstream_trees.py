"""An upstream tree is stored once per exact commit and read back after a restart."""

import asyncio
import importlib

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import HarnessUpstreamTree
from ge_api.services import harness_sources
from ge_api.services import harness_upstream as upstream
from ge_api.testing import as_user

REVISION = "c" * 40


def stub_upstream(monkeypatch, reads: list[str], sizes: dict[str, int]) -> None:
    """Answer HEAD and archive downloads without network access, recording each one."""

    async def head(client, repo):
        """Resolve every repository to the same exact commit."""
        return REVISION

    async def read(client, url, limit):
        """Record one upstream download."""
        reads.append(url)
        return b"archive"

    monkeypatch.setattr(upstream, "head_commit", head)
    monkeypatch.setattr(upstream, "read_bounded", read)
    monkeypatch.setattr(upstream, "archive_tree", lambda data: dict(sizes))






HEAD = "d" * 40






def test_catalog_pins_skip_a_harbor_agent_that_cannot_import(monkeypatch):
    """A Harbor agent whose optional import fails stays in the catalog and pins no
    GitHub commit, so every other entry's pins are still read."""
    real = harness_sources.item_location
    failed: list[str] = []

    def location(item, view):
        """Fail one Harbor implementation's import, as a missing optional extra does."""
        if item.id == "computer-1":
            failed.append(item.id)
            raise ModuleNotFoundError("No module named 'harbor.agents.computer_1'")
        return real(item, view)

    monkeypatch.setattr(harness_sources, "item_location", location)
    # okf/agents/catalog.json pins mcp-atlas-reference and mcp-atlas-lhaw-python here.
    assert harness_sources.catalog_pins("scaleapi/mcp-atlas") == {
        "f24ba3fb0bfa484c86acb28431fad6d7282455f9",
        "5e39dbe398fefccd1590e4f8b2c71a47bca11ec1",
    }
    assert failed == ["computer-1"]


def test_catalog_pins_build_the_catalog_once(monkeypatch):
    """The pin walk builds the catalog once, not again for each entry it resolves."""
    real = harness_sources.list_agent_catalog
    builds: list[int] = []

    def counted():
        """Build the real catalog, counting each build."""
        builds.append(1)
        return real()

    monkeypatch.setattr(harness_sources, "list_agent_catalog", counted)
    assert harness_sources.catalog_pins("scaleapi/mcp-atlas") == {
        "f24ba3fb0bfa484c86acb28431fad6d7282455f9",
        "5e39dbe398fefccd1590e4f8b2c71a47bca11ec1",
    }
    assert len(builds) == 1


def table_rows() -> sa.Select:
    """Count every stored tree row."""
    return sa.select(sa.func.count()).select_from(HarnessUpstreamTree)






async def stored_rows(sessions: async_sessionmaker) -> int:
    """Count the committed tree rows, read through a fresh session."""
    async with sessions() as session:
        rows = await session.scalar(
            sa.select(sa.func.count()).select_from(HarnessUpstreamTree)
        )
    return rows or 0




