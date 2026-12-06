"""Stored source authority and write-time pins survive upstream downloads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import harness_sources, harness_upstream
from ge_api.services.agent_catalog import HarnessCatalog, HarnessCatalogItem
from ge_core.agent_catalog import load_agent_catalog

HEAD = "d" * 40


def catalog_payload(*items):
    """Represent the JSONB payload written by the catalog publisher."""
    return HarnessCatalog(
        items=[HarnessCatalogItem.model_validate(item.model_dump()) for item in items]
    ).model_dump(mode="json")


@pytest.mark.anyio
async def test_catalog_pins_skip_a_harbor_agent_that_cannot_import(monkeypatch):
    """An optional Harbor import cannot hide another entry's stored GitHub pin."""
    items = load_agent_catalog().items
    broken = items[0].model_copy(update={"id": "computer-1", "origin": "harbor_native"})
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=catalog_payload(broken, *items))
    )
    real = harness_sources.item_location
    failed = []

    def location(item, view):
        """Fail one implementation's optional extra while resolving other sources."""
        if item.id == "computer-1":
            failed.append(item.id)
            raise ModuleNotFoundError("No module named 'harbor.agents.computer_1'")
        return real(item, view)

    monkeypatch.setattr(harness_sources, "item_location", location)
    assert await harness_sources.catalog_pins(session, "scaleapi/mcp-atlas") == {
        "f24ba3fb0bfa484c86acb28431fad6d7282455f9",
        "5e39dbe398fefccd1590e4f8b2c71a47bca11ec1",
    }
    assert failed == ["computer-1"]
    session.scalar.assert_awaited_once()


@pytest.mark.anyio
async def test_head_pruning_reads_current_stored_pins_after_download(monkeypatch):
    """A catalog published during the download protects its new pin at write time."""
    item = (
        load_agent_catalog()
        .items[0]
        .model_copy(
            update={
                "upstream_url": "https://github.com/example/source",
                "upstream_revision": "b" * 40,
            }
        )
    )
    events = []
    session = SimpleNamespace(
        scalar=AsyncMock(), execute=AsyncMock(), commit=AsyncMock()
    )
    published = False

    async def scalar(statement):
        """Return a tree miss, then the catalog published while bytes downloaded."""
        if "harness_upstream_trees" in str(statement):
            events.append("tree read")
            return None
        assert published
        events.append("catalog read")
        return catalog_payload(item)

    async def commit():
        """Record transaction release before download and after the tree write."""
        events.append("commit")

    async def download(*args):
        """Publish a new pin while no database transaction holds the connection."""
        nonlocal published
        assert events == ["tree read", "commit"]
        events.append("download")
        published = True
        return b"archive"

    session.scalar.side_effect = scalar
    session.commit.side_effect = commit
    monkeypatch.setattr(harness_upstream, "read_bounded", download)
    monkeypatch.setattr(harness_upstream, "archive_tree", lambda _: {"main.py": 12})

    async def keep():
        """Resolve pins from the row current when the tree write begins."""
        return await harness_sources.catalog_pins(session, "example/source")

    result = await harness_upstream.tree_sizes(
        session, object(), "example/source", HEAD, store=True, keep=keep
    )
    assert result == {"main.py": 12}
    assert events == ["tree read", "commit", "download", "catalog read", "commit"]
    assert session.scalar.await_count == 2
    insert, delete = [call.args[0] for call in session.execute.await_args_list]
    assert "ON CONFLICT (repo, revision) DO NOTHING" in str(insert)
    compiled = delete.compile(dialect=postgresql.dialect())
    assert compiled.params["revision_1"] == [HEAD, "b" * 40]
    assert compiled.params["repo_1"] == "example/source"


@pytest.mark.anyio
async def test_stored_tree_needs_no_network_or_pin_read(monkeypatch):
    """An existing immutable tree returns directly without rebuilding or pruning."""
    session = SimpleNamespace(scalar=AsyncMock(return_value={"main.py": 4}))
    download = AsyncMock(side_effect=AssertionError("network on a stored tree"))
    keep = AsyncMock(side_effect=AssertionError("pins read without a write"))
    monkeypatch.setattr(harness_upstream, "read_bounded", download)
    assert await harness_upstream.tree_sizes(
        session, object(), "example/source", HEAD, store=True, keep=keep
    ) == {"main.py": 4}
    session.scalar.assert_awaited_once()
    download.assert_not_awaited()
    keep.assert_not_awaited()
