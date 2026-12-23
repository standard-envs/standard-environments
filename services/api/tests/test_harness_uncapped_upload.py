"""Source uploads have no slot, compressed-size or deadline limit and stream in."""

import asyncio
import gzip
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api import deps
from ge_api.db.tables import HarnessVersion
from ge_api.routers import harnesses, mcp_catalog
from ge_api.services import harness_upstream, repo_sources
from ge_api.services.harness_workers import source_stream
from ge_cli_core.harness_package import SourceFiles, pack
from ge_core.github_app import Repository, TreeEntry
from ge_core.ports.identity import Principal, Role

HARNESS = "/harnesses/versions"
MCP = "/mcp-catalog/servers?name=n&group=g&language=python&transport=http"
UPLOADS = [HARNESS, MCP]
MIB = bytes(1 << 20)


@pytest.fixture
def app():
    """Both upload routers, with database, storage and GitHub left unused."""
    app = FastAPI()
    app.include_router(harnesses.router)
    app.include_router(mcp_catalog.router)

    def principal():
        """An admin, who may push to either route."""
        return Principal(user_id="alice", role=Role.ADMIN)

    def unused():
        """A dependency no refused body reaches."""
        return None

    def services():
        """The key prefix the upload routes pass on."""
        return SimpleNamespace(
            settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
        )

    app.dependency_overrides[deps.get_current_user] = principal
    app.dependency_overrides[deps.get_session] = unused
    app.dependency_overrides[deps.get_object_storage] = unused
    app.dependency_overrides[deps.get_services] = services
    return app


@pytest.fixture
def parser(monkeypatch):
    """Replace both routes' parser; the refusal it raises reports what it read."""

    def use(function):
        """Install *function* as the harness and the MCP parser."""
        monkeypatch.setattr(harnesses, "unpack", function)
        monkeypatch.setattr(mcp_catalog, "unpack", function)

    def length(source):
        """Read the whole body and refuse it by its length."""
        raise ValueError(f"read {len(source.read())}")

    use(length)
    return use


def client(app):
    """An in-process client for *app*."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.parametrize("path", UPLOADS)
@pytest.mark.parametrize("damage", ["missing", "checksum"])
async def test_upload_rejects_bad_gzip_end_before_ingest(
    app, monkeypatch, path, damage
):
    """Both upload routes reject incomplete gzip streams before any storage work."""
    harness_ingest, mcp_ingest = AsyncMock(), AsyncMock()
    monkeypatch.setattr(harnesses, "ingest", harness_ingest)
    monkeypatch.setattr(mcp_catalog, "ingest_server", mcp_ingest)
    data = pack({"se.toml": b'[harness]\nname="test"\n'})
    data = (
        data[:-8]
        if damage == "missing"
        else data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
    )
    async with client(app) as http:
        response = await http.post(path, content=data)
    assert response.status_code == 422
    assert response.json()["detail"] == "Expected a complete .tar.gz source archive"
    harness_ingest.assert_not_awaited()
    mcp_ingest.assert_not_awaited()


@pytest.mark.parametrize("budget", ["early", "drain"])
async def test_browsing_archive_budget_still_falls_back(monkeypatch, budget):
    """An archive budget refusal still uses the GitHub metadata fallback."""
    from ge_cli_core import harness_package

    data = pack({"root/source.py": b"ab"})
    if budget == "early":
        monkeypatch.setattr(harness_upstream, "MAX_UNPACKED", 1)
    else:
        raw = gzip.decompress(data)
        monkeypatch.setattr(harness_package, "MAX_UNPACKED", len(raw))
        monkeypatch.setattr(harness_package, "MAX_METADATA_BYTES", 0)
        data = gzip.compress(raw + bytes(100_000))
    requested = []

    def answer(request):
        """Return an over-budget archive and a valid metadata tree."""
        requested.append(request.url.host)
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=data)
        return httpx.Response(
            200,
            json={
                "tree": [
                    {"path": "source.py", "type": "blob", "mode": "100644", "size": 2}
                ]
            },
        )

    session = Mock(scalar=AsyncMock(return_value=None), commit=AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        sizes = await harness_upstream.tree_sizes(session, http, "o/r", "a" * 40)
    assert sizes == {"source.py": 2}
    assert requested == ["codeload.github.com", "api.github.com"]


@pytest.mark.parametrize("path", UPLOADS)
async def test_a_body_over_32_mib_reaches_the_parser(app, parser, path):
    """No compressed-size limit refuses the upload before it is read."""

    async def body():
        """Send 33 MiB."""
        for _ in range(33):
            yield MIB

    async with client(app) as http:
        response = await http.post(path, content=body())
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == f"read {33 << 20}"


@pytest.mark.parametrize("path", UPLOADS)
async def test_uploads_run_side_by_side(app, parser, path):
    """One caller's third upload is read while two others are still arriving."""
    release = asyncio.Event()

    async def body(started):
        """Send one chunk and hold the rest until released."""
        started.set()
        yield b"a"
        await release.wait()

    async with client(app) as http:
        started = [asyncio.Event() for _ in range(3)]
        tasks = [
            asyncio.create_task(http.post(path, content=body(event)))
            for event in started
        ]
        try:
            for event, task in zip(started, tasks, strict=True):
                waiter = asyncio.create_task(event.wait())
                await asyncio.wait(
                    [waiter, task], timeout=0.5, return_when=asyncio.FIRST_COMPLETED
                )
                waiter.cancel()
            assert [t.result().status_code for t in tasks if t.done()] == []
            release.set()
            responses = await asyncio.gather(*tasks)
            assert [r.status_code for r in responses] == [422, 422, 422]
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)


@asynccontextmanager
async def pending_source_tree(http, monkeypatch):
    """Hold an actual tree request at its lookup while the caller sends another."""
    started = asyncio.Event()

    async def lookup(*args):
        """Suspend the tree handler at its lookup until cancellation."""
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(harnesses, "source_tree", lookup)
    pending = asyncio.create_task(http.get("/harnesses/aider/tree"))
    try:
        await asyncio.wait_for(started.wait(), 0.5)
        yield
        assert not pending.done()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("path", UPLOADS)
async def test_a_busy_source_read_does_not_refuse_an_upload(
    app, parser, monkeypatch, path
):
    """The caller's upload reaches the parser while its tree lookup waits."""
    async with client(app) as http, pending_source_tree(http, monkeypatch):
        response = await http.post(path, content=b"abc")
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "read 3"


@pytest.mark.parametrize("path", UPLOADS)
async def test_a_slow_body_has_no_total_deadline(app, parser, monkeypatch, path):
    """An hour of event-loop time between two chunks does not end the upload."""

    async def body():
        """Send a chunk, move the loop's clock an hour on, then send another."""
        loop = asyncio.get_running_loop()
        now = loop.time
        yield b"a"
        monkeypatch.setattr(loop, "time", lambda: now() + 3600)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        yield b"b"

    async with client(app) as http:
        response = await http.post(path, content=body())
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "read 2"


@pytest.mark.parametrize("path", UPLOADS)
async def test_the_parser_reads_while_the_upload_arrives(app, parser, path):
    """The second chunk is sent only once the parser has read the first."""
    seen = asyncio.Event()
    loop = asyncio.get_running_loop()

    def parse(source):
        """Signal the first chunk, then refuse with the rest of the body."""
        assert source.read(5) == b"first"
        loop.call_soon_threadsafe(seen.set)
        raise ValueError(source.read().decode())

    async def body():
        """Wait for the parser between two chunks."""
        yield b"first"
        await asyncio.wait_for(seen.wait(), 0.5)
        yield b"second"

    parser(parse)
    async with client(app) as http:
        response = await http.post(path, content=body())
    assert response.json()["detail"] == "second"


@pytest.mark.parametrize("outcome", ["invalid", "saved", "disconnected"])
async def test_the_parser_reads_while_the_repository_archive_arrives(
    app, monkeypatch, outcome
):
    """An import releases its connection, leaves the loaded source alone and hands
    the authorized repository to the save, which answers 404 for a removed source."""
    valid_archive = outcome != "invalid"
    seen = asyncio.Event()
    loop = asyncio.get_running_loop()
    session = SimpleNamespace(commit=AsyncMock(), flush=AsyncMock())
    source = SimpleNamespace(full_name="o/r", default_branch="main")
    repository = Repository(1, "o/renamed", "trunk", False)
    manifest = b'[harness]\nname="renamed"\n'

    async def authorize(*args):
        """Require the lookup transaction to end before calling GitHub."""
        session.commit.assert_awaited_once()
        return "test-token", repository

    async def archive(token, full_name, revision):
        """Use the authorized name without staging it on the saved source."""
        assert full_name == repository.full_name
        assert source.full_name == "o/r"
        assert source.default_branch == "main"
        session.flush.assert_not_awaited()
        yield b"first"
        await asyncio.wait_for(seen.wait(), 0.5)
        yield b"second"

    def parse(source):
        """Signal that parsing began and return the supplied manifest when valid."""
        assert source.read(5) == b"first"
        loop.call_soon_threadsafe(seen.set)
        assert source.read() == b"second"
        if not valid_archive:
            raise ValueError("invalid archive")
        files = SourceFiles()
        files["se.toml"] = manifest
        return files

    github = Mock(
        head_commit=AsyncMock(return_value="a" * 40),
        tree=AsyncMock(
            return_value=[
                TreeEntry("se.toml", "100644", "blob", "b" * 40, len(manifest))
            ]
        ),
        archive=archive,
    )
    monkeypatch.setattr(
        repo_sources, "load_repo_source", AsyncMock(return_value=source)
    )
    monkeypatch.setattr(repo_sources, "authorize_source_access", authorize)
    monkeypatch.setattr(harnesses, "unpack_repository", parse)
    ingest = AsyncMock(
        return_value=HarnessVersion(
            version_id=uuid4(),
            name="renamed",
            owner_id="alice",
            digest="sha256:" + "c" * 64,
            size_bytes=len(manifest),
            provenance="connected-repository",
            created_at=datetime.now(UTC),
        )
    )
    if outcome == "disconnected":
        ingest.side_effect = repo_sources.RepoSourceNotFound("no repository source x")
    monkeypatch.setattr(harnesses, "ingest", ingest)
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.get_github_app] = lambda: github

    async with client(app) as http, pending_source_tree(http, monkeypatch):
        response = await http.post(
            "/harnesses/imports",
            json={"source_id": "00000000-0000-0000-0000-000000000001"},
        )
    if valid_archive:
        assert response.status_code == (201 if outcome == "saved" else 404)
        ingest.assert_awaited_once()
        assert ingest.call_args.kwargs["source"] is source
        assert ingest.call_args.kwargs["repository"] is repository
    else:
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == "invalid archive"
        ingest.assert_not_awaited()
    if outcome == "disconnected":
        assert response.json()["detail"] == "no repository source x"
    assert (source.full_name, source.default_branch) == ("o/r", "main")
    session.commit.assert_awaited_once()
    github.head_commit.assert_awaited_once_with("test-token", "o/renamed", "trunk")


async def test_browsing_reads_a_large_upstream_archive_as_it_arrives(monkeypatch):
    """An archive over 32 MiB is listed from its own stream, not the tree API."""
    seen = asyncio.Event()
    loop = asyncio.get_running_loop()
    asked = []

    def parse(source):
        """Signal the first chunk, then read the rest."""
        assert source.read(5) == b"first"
        loop.call_soon_threadsafe(seen.set)
        source.read()
        return {"a.py": 1}

    async def body():
        """Send the second chunk only once the parser has read the first."""
        yield b"first"
        await asyncio.wait_for(seen.wait(), 0.5)
        for _ in range(33):
            yield MIB

    def answer(request):
        """Serve the codeload archive and record what was asked."""
        asked.append(request.url.host)
        return httpx.Response(200, content=body())

    monkeypatch.setattr(harness_upstream, "archive_tree", parse)
    session = Mock(scalar=AsyncMock(return_value=None), commit=AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        sizes = await harness_upstream.tree_sizes(session, http, "o/r", "a" * 40)
    assert sizes == {"a.py": 1}
    assert asked == ["codeload.github.com"]


async def test_an_archive_is_parsed_on_an_archive_reader_thread():
    """Parsing stays off the default pool, on threads named for what they read."""

    async def body():
        """Send one chunk."""
        yield b"x"

    name = await source_stream(lambda _: threading.current_thread().name, body())
    assert name.startswith("archive-reader")
