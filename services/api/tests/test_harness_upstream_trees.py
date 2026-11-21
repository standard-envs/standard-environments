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


# Review (eq-42), shown invalid: ticket 42 is judged by trees held per process and
# repeat downloads, both pinned here, not latency; it removes a process holder (Code
# rule 13), so the timing rules for performance fixes do not apply (2026-11-21).
async def test_a_tree_seen_before_is_read_from_its_row_after_a_restart(
    client, monkeypatch
):
    """A restarted process answers a commit it has listed before with no download."""
    reads: list[str] = []
    stub_upstream(monkeypatch, reads, {"main.py": 9})
    headers = as_user("dev-contributor")
    first = await client.get(
        "/harnesses/codex/tree", params={"refresh": "true"}, headers=headers
    )
    assert first.status_code == 200, first.text
    # A restart begins with fresh module state; only stored rows survive it.
    importlib.reload(upstream)
    stub_upstream(monkeypatch, reads, {"main.py": 9})
    second = await client.get(
        "/harnesses/codex/tree", params={"revision": REVISION}, headers=headers
    )
    assert second.status_code == 200, second.text
    assert second.json()["sizes"] == {"main.py": 9}
    assert len(reads) == 1


async def test_commits_a_caller_names_are_listed_but_never_stored(
    client, session, monkeypatch
):
    """A revision named in the request is downloaded and listed but adds no row,
    so a caller cannot grow the shared table by walking a repository's history."""
    reads: list[str] = []
    stub_upstream(monkeypatch, reads, {"main.py": 9})
    for digit in "01234":
        response = await client.get(
            "/harnesses/codex/tree",
            params={"revision": digit * 40},
            headers=as_user("dev-contributor"),
        )
        assert response.status_code == 200, response.text
        assert response.json()["sizes"] == {"main.py": 9}
    assert len(reads) == 5
    assert await session.scalar(table_rows()) == 0


HEAD = "d" * 40


@pytest.mark.parametrize(
    ("params", "stored"),
    [
        ({}, REVISION),
        ({"revision": REVISION}, REVISION),
        ({"refresh": "true"}, HEAD),
        ({"revision": REVISION, "refresh": "true"}, REVISION),
    ],
)
async def test_a_commit_the_server_chose_is_stored(
    client, session, monkeypatch, params, stored
):
    """The catalog pin, named in the request or not, and the HEAD a Refresh resolves
    are commits the server chose; a named revision wins over a Refresh."""
    stub_upstream(monkeypatch, [], {"main.py": 9})

    async def head(client, repo):
        """Resolve HEAD to a commit other than the catalog pin."""
        return HEAD

    monkeypatch.setattr(upstream, "head_commit", head)
    pinned = harness_sources.SourceLocation(
        kind="github",
        repository="https://github.com/example/pinned",
        revision=REVISION,
        paths=[],
    )
    monkeypatch.setattr(harness_sources, "source_location", lambda name, view: pinned)
    response = await client.get(
        "/harnesses/codex/tree", params=params, headers=as_user("dev-contributor")
    )
    assert response.status_code == 200, response.text
    rows = await session.scalars(sa.select(HarnessUpstreamTree.revision))
    assert rows.all() == [stored]


@pytest.mark.parametrize(
    "head_listing",
    [("codex", {"refresh": "true"}), ("follows-head", {})],
    ids=["refresh-of-a-pinned-location", "listing-of-an-unpinned-location"],
)
async def test_a_new_head_row_replaces_the_last_one_and_keeps_the_catalog_pin(
    client, session, monkeypatch, head_listing
):
    """HEAD moves, so each stored HEAD row replaces its repository's last one; every
    catalog entry's pin in that repository and other repositories' rows stay."""
    stub_upstream(monkeypatch, [], {"main.py": 9})
    session.add(HarnessUpstreamTree(repo="example/other", revision=HEAD, sizes={}))
    await session.commit()
    heads = iter(digit * 40 for digit in "123")
    second_pin = "5" * 40

    async def head(client, repo):
        """Resolve HEAD to a new commit each time a listing asks for it."""
        return next(heads)

    monkeypatch.setattr(upstream, "head_commit", head)
    pinned, also_pinned, follows_head = (
        harness_sources.SourceLocation(
            kind="github",
            repository="https://github.com/example/moving",
            revision=revision,
            paths=[],
        )
        for revision in (REVISION, second_pin, None)
    )
    locations = {"codex": pinned, "mcp-atlas-reference": also_pinned}
    monkeypatch.setattr(
        harness_sources,
        "source_location",
        lambda name, view: locations.get(name, follows_head),
    )
    monkeypatch.setattr(
        harness_sources,
        "item_location",
        lambda item, view: locations.get(item.id, follows_head),
    )
    headers = as_user("dev-contributor")
    pins = [("codex", {}), ("mcp-atlas-reference", {})]
    for name, params in pins + [head_listing] * 3:
        response = await client.get(
            f"/harnesses/{name}/tree", params=params, headers=headers
        )
        assert response.status_code == 200, response.text
    rows = await session.execute(
        sa.select(HarnessUpstreamTree.repo, HarnessUpstreamTree.revision).order_by(
            HarnessUpstreamTree.repo, HarnessUpstreamTree.revision
        )
    )
    assert [tuple(row) for row in rows] == sorted(
        [
            ("example/moving", "3" * 40),
            ("example/moving", REVISION),
            ("example/moving", second_pin),
            ("example/other", HEAD),
        ]
    )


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


async def test_a_catalog_revision_that_is_not_a_commit_is_refused(client, monkeypatch):
    """A catalog pin that is not a commit sha is never listed or stored.
    A tag or branch can move, so its tree can change under the same name."""
    reads: list[str] = []
    stub_upstream(monkeypatch, reads, {"main.py": 9})
    tagged = harness_sources.SourceLocation(
        kind="github",
        repository="https://github.com/example/tagged",
        revision="v1.0",
        paths=[],
    )
    monkeypatch.setattr(harness_sources, "source_location", lambda name, view: tagged)
    response = await client.get(
        "/harnesses/codex/tree", headers=as_user("dev-contributor")
    )
    assert response.status_code == 422, response.text
    assert "exact commit" in response.json()["detail"]
    assert reads == []


async def test_two_first_listings_of_one_commit_store_one_row(
    isolated_engine, monkeypatch
):
    """Two processes listing a new commit at once both answer it from one stored row."""
    both_missed = asyncio.Barrier(2)

    async def read(client, url, limit):
        """Hold each download until both listings have missed the stored row."""
        await both_missed.wait()
        return b"archive"

    monkeypatch.setattr(upstream, "read_bounded", read)
    monkeypatch.setattr(upstream, "archive_tree", lambda data: {"main.py": 9})
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)

    async def list_once() -> dict[str, int]:
        """List the commit in its own session, committed as `get_session` does."""
        async with httpx.AsyncClient() as http, sessions() as session:
            sizes = await upstream.tree_sizes(
                session, http, "example/race", REVISION, store=True
            )
            await session.commit()
        return sizes

    assert await asyncio.gather(list_once(), list_once()) == [{"main.py": 9}] * 2
    assert await stored_rows(sessions) == 1


async def stored_rows(sessions: async_sessionmaker) -> int:
    """Count the committed tree rows, read through a fresh session."""
    async with sessions() as session:
        rows = await session.scalar(
            sa.select(sa.func.count()).select_from(HarnessUpstreamTree)
        )
    return rows or 0


async def test_a_first_listing_holds_no_transaction_while_it_downloads(
    isolated_engine, monkeypatch
):
    """The listing's connection goes back to the pool before its GitHub download."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    held: list[bool] = []
    async with httpx.AsyncClient() as http, sessions() as session:

        async def read(client, url, limit):
            """Record whether the listing still holds a transaction mid-download."""
            held.append(session.in_transaction())
            return b"archive"

        monkeypatch.setattr(upstream, "read_bounded", read)
        monkeypatch.setattr(upstream, "archive_tree", lambda data: {"main.py": 9})
        await upstream.tree_sizes(session, http, "example/held", REVISION, store=True)
    assert held == [False]


async def test_a_stored_tree_outlives_a_request_that_fails_after_listing(
    isolated_engine, monkeypatch
):
    """A request that fails after the listing still leaves its row for the next one."""
    stub_upstream(monkeypatch, [], {"main.py": 9})
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with httpx.AsyncClient() as http, sessions() as session:
        await upstream.tree_sizes(session, http, "example/kept", REVISION, store=True)
        # `get_session` rolls back when the handler raises after this call.
        await session.rollback()
    assert await stored_rows(sessions) == 1
