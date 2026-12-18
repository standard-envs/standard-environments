"""MCP catalogue routes: who may call them and the shapes M3 builds against."""

import asyncio
import io
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from ge_api import deps
from ge_api.db.tables import McpCatalogServer, McpCatalogVersion
from ge_api.main import _apply_private_cache_boundary
from ge_api.routers import harnesses, mcp_catalog
from ge_api.services import launch_admission, launch_gate, transfer_metering
from ge_cli_core.harness_package import pack
from ge_core.ports.identity import BillingPlan, Principal, Role

FILES = {"README.md": b"A server.\n", "docs/README.md": b"nested\n", "s.py": b"x\n"}
ARCHIVE = pack(FILES)


def _server(**changed) -> McpCatalogServer:
    """A stored row as the sync writes it."""
    values = dict(
        slug="archipelago-calendar",
        name="calendar",
        group_name="archipelago",
        language="python",
        transport="http",
        upstream=None,
        version_or_pin="3.0.1",
        tool_count=7,
        needs_credentials=None,
        description="A server.",
        license="MIT",
        tool_names=["list_events"],
        digest="sha256:" + "a" * 64,
        size_bytes=len(ARCHIVE),
        updated_at=datetime(2026, 12, 5, tzinfo=UTC),
    )
    values.update(changed)
    return McpCatalogServer(**values)


@pytest.fixture
def session():
    """A session holding one server and none of its older versions."""
    row = _server()
    session = Mock()
    session.get = AsyncMock(
        side_effect=lambda table, key, **_: (
            row if table is McpCatalogServer and key == row.slug else None
        )
    )
    session.scalars = AsyncMock(return_value=[row])
    session.execute = AsyncMock(return_value=Mock())
    session.execute.return_value.one_or_none.return_value = None
    session.close = AsyncMock()
    session.commit = AsyncMock()
    return session


@pytest.fixture
def storage():
    """A store that serves the packed FILES archive for any digest."""
    storage = Mock()
    storage.open_reader.return_value.__enter__ = lambda self: io.BytesIO(ARCHIVE)
    storage.open_reader.return_value.__exit__ = lambda self, *exc: None
    return storage


@pytest.fixture
def client(session, storage, monkeypatch):
    """The router alone, with the caller's role read from a test header."""
    app = FastAPI()
    app.include_router(mcp_catalog.router)
    monkeypatch.setattr(transfer_metering, "_record_best_effort", AsyncMock())

    async def principal(request: Request) -> Principal:
        """Sign in as the header's role, or refuse when it is absent."""
        role = request.headers.get("x-test-role")
        if role is None:
            raise HTTPException(401, "Not signed in")
        return Principal(user_id="u1", role=Role(role))

    app.dependency_overrides[deps.get_current_user] = principal
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.get_object_storage] = lambda: storage
    app.dependency_overrides[deps.get_services] = lambda: SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


SIGNED_IN = {"x-test-role": "contributor"}


SOURCE_READS = [
    ("GET", "/archipelago-calendar/tree"),
    ("GET", "/archipelago-calendar/file?path=README.md"),
    ("GET", "/archipelago-calendar/archive"),
    ("HEAD", "/archipelago-calendar/archive"),
]


async def test_reads_need_a_signed_in_caller(client, storage):
    """Every read, the source bytes included, refuses an anonymous caller."""
    reads = [("GET", ""), ("GET", "/archipelago-calendar"), *SOURCE_READS]
    async with client:
        for method, path in reads:
            response = await client.request(method, f"/mcp-catalog{path}")
            assert response.status_code == 401, (method, path)
    storage.open_reader.assert_not_called()


@pytest.mark.parametrize(("method", "path"), SOURCE_READS)
async def test_source_reads_finish_while_another_read_is_busy(
    client, session, storage, method, path
):
    """A signed-in caller can complete a source read while its first read waits."""
    started = asyncio.Event()
    find_row = session.get.side_effect
    open_reader = storage.open_reader.return_value

    async def lookup(*args, **kwargs):
        """Hold the first lookup and let the overlapping request read its row."""
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()
        return find_row(*args, **kwargs)

    session.get.side_effect = lookup
    # Archive downloads meter first, then close; tree and file reads commit.
    release = session.close if path.endswith("/archive") else session.commit

    def open_after_release(*args, **kwargs):
        """Require the overlapping request to give its connection back before CAS."""
        release.assert_awaited_once()
        return open_reader

    storage.open_reader.side_effect = open_after_release
    async with client:
        pending = asyncio.create_task(
            client.get("/mcp-catalog/archipelago-calendar/tree", headers=SIGNED_IN)
        )
        try:
            await asyncio.wait_for(started.wait(), 0.5)
            response = await client.request(
                method, f"/mcp-catalog{path}", headers=SIGNED_IN
            )
            assert response.status_code == 200, response.text
            storage.open_reader.assert_called_once()
            assert not pending.done()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_the_list_is_bare_and_names_the_group_field_group(client):
    """M3's contract: a bare list whose rows carry `group`, never `group_name`."""
    async with client:
        response = await client.get("/mcp-catalog", headers=SIGNED_IN)
    assert response.status_code == 200
    [row] = response.json()
    assert row["group"] == "archipelago" and "group_name" not in row
    assert set(row) == {
        "slug",
        "name",
        "group",
        "language",
        "transport",
        "upstream",
        "version_or_pin",
        "tool_count",
        "needs_credentials",
        "description",
        "tool_names",
        "license",
        "digest",
        "updated_at",
    }


async def test_an_unknown_server_is_not_found(client):
    """A slug with no row is a 404 on detail, tree and archive alike."""
    async with client:
        for path in ("", "/tree", "/archive"):
            response = await client.get(f"/mcp-catalog/nope{path}", headers=SIGNED_IN)
            assert response.status_code == 404, path


async def test_the_tree_is_an_mcp_source_tree_opening_the_root_readme(client):
    """kind mcp, the slug as repository, the digest as revision, root README first."""
    async with client:
        response = await client.get(
            "/mcp-catalog/archipelago-calendar/tree", headers=SIGNED_IN
        )
    body = response.json()
    assert (body["kind"], body["view"]) == ("mcp", "original")
    assert body["repository"] == "archipelago-calendar"
    assert body["revision"] == "sha256:" + "a" * 64
    assert body["entrypoints"] == ["README.md"]
    assert body["sizes"]["s.py"] == 2


async def test_a_file_at_an_unknown_revision_is_not_found(client):
    """A revision the server never held is refused rather than read."""
    async with client:
        response = await client.get(
            "/mcp-catalog/archipelago-calendar/file",
            params={"path": "README.md", "revision": "sha256:" + "b" * 64},
            headers=SIGNED_IN,
        )
    assert response.status_code == 404
    assert response.json()["detail"] == "MCP server revision not found"


async def test_a_file_at_a_held_revision_reads_that_archive(client, session, storage):
    """An older digest in the versions table opens its own archive."""
    older = McpCatalogVersion(
        slug="archipelago-calendar",
        digest="sha256:" + "b" * 64,
        size_bytes=len(ARCHIVE),
    )
    current = _server()

    def lookup(table, key, **_):
        """End the read transaction after both catalogue lookups finish."""
        session.commit.assert_not_awaited()
        return current if table is McpCatalogServer else older

    def open_after_commit(*args, **kwargs):
        """Require the historical archive read to start after the commit."""
        session.commit.assert_awaited_once()
        return io.BytesIO(ARCHIVE)

    session.get.side_effect = lookup
    storage.open_reader.side_effect = open_after_commit
    async with client:
        response = await client.get(
            "/mcp-catalog/archipelago-calendar/file",
            params={"path": "README.md", "revision": older.digest},
            headers=SIGNED_IN,
        )
    assert response.text == "A server.\n"
    storage.open_reader.assert_called_once_with(
        older.digest, expected_size=len(ARCHIVE)
    )


async def test_a_raw_file_downloads_its_exact_bytes_as_an_attachment(
    client, session, storage
):
    """raw=true serves binary bytes untouched, as an unsniffed attachment."""
    binary = pack({"README.md": b"A server.\n", "logo.png": b"\x89PNG\x00\xff"})
    row = _server(size_bytes=len(binary))
    session.get.side_effect = lambda table, key, **_: row
    storage.open_reader.return_value.__enter__ = lambda self: io.BytesIO(binary)
    async with client:
        response = await client.get(
            "/mcp-catalog/archipelago-calendar/file",
            params={"path": "logo.png", "raw": "true"},
            headers=SIGNED_IN,
        )
    assert response.status_code == 200, response.text
    assert response.content == b"\x89PNG\x00\xff"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"].startswith("attachment;")
    storage.open_reader.assert_called_once_with(row.digest, expected_size=len(binary))


@pytest.mark.parametrize(
    ("content", "detail"),
    [
        (b"a\x00b", "File is binary or exceeds 1 MiB; download the archive"),
        (
            b"a" * (1024 * 1024 + 1),
            "File is binary or exceeds 1 MiB; download the archive",
        ),
        (b"\xff\xfe", "File is not UTF-8; download the archive"),
    ],
)
async def test_a_preview_refuses_binary_oversized_and_non_utf8_files(
    client, session, storage, content, detail
):
    """Only UTF-8 text up to 1 MiB previews inline; the rest must be downloaded."""
    archive = pack({"README.md": b"A server.\n", "f": content})
    row = _server(size_bytes=len(archive))
    session.get.side_effect = lambda table, key, **_: row
    storage.open_reader.return_value.__enter__ = lambda self: io.BytesIO(archive)
    async with client:
        response = await client.get(
            "/mcp-catalog/archipelago-calendar/file",
            params={"path": "f"},
            headers=SIGNED_IN,
        )
    assert response.status_code == 422
    assert response.json()["detail"] == detail


@pytest.mark.parametrize(
    ("method", "path", "bodies"),
    [
        ("get", "/mcp-catalog/{slug}/archive", ["application/gzip"]),
        ("head", "/mcp-catalog/{slug}/archive", []),
        ("get", "/mcp-catalog/{slug}/file", ["text/plain", "application/octet-stream"]),
        ("get", "/harnesses/versions/{version_id}/archive", ["application/gzip"]),
        ("head", "/harnesses/versions/{version_id}/archive", []),
        ("get", "/harnesses/{name}/archive", ["application/gzip"]),
        ("head", "/harnesses/{name}/archive", []),
        ("get", "/harnesses/{name}/file", ["text/plain", "application/octet-stream"]),
        (
            "get",
            "/harnesses/versions/{version_id}/file",
            ["text/plain", "application/octet-stream"],
        ),
    ],
)
def test_source_routes_publish_the_bytes_they_answer(method, path, bodies):
    """OpenAPI lists each source route's byte bodies, never a JSON one."""
    app = FastAPI()
    app.include_router(mcp_catalog.router)
    app.include_router(harnesses.router)
    responses = app.openapi()["paths"][path][method]["responses"]
    assert sorted(responses["200"].get("content", {})) == sorted(bodies)


async def test_the_archive_head_matches_get_without_a_body(client):
    """HEAD runs the same checks and returns the download's headers only."""
    async with client:
        got = await client.get(
            "/mcp-catalog/archipelago-calendar/archive", headers=SIGNED_IN
        )
        head = await client.head(
            "/mcp-catalog/archipelago-calendar/archive", headers=SIGNED_IN
        )
    assert got.content == ARCHIVE and head.content == b""
    assert head.headers["content-disposition"] == got.headers["content-disposition"]


async def test_prepaid_mcp_source_gate_applies_only_to_get_downloads(
    client, session, monkeypatch
):
    """An empty prepaid balance leaves source previews and HEAD available."""
    session.execute.return_value.one_or_none.return_value = SimpleNamespace(
        organization_id=UUID("f834127f-bfff-4def-a8ca-6da66931c3b9"),
        charges_from=datetime(2026, 1, 1, tzinfo=UTC),
        plan=BillingPlan.PREPAID,
        balance_cents=0,
    )
    monkeypatch.setattr(
        launch_gate,
        "in_flight_charges",
        AsyncMock(return_value=SimpleNamespace(total_in_flight_cents=0)),
    )
    monkeypatch.setattr(
        launch_admission,
        "require_prepaid_launch_balance",
        launch_gate.require_prepaid_launch_balance,
    )
    url = "/mcp-catalog/archipelago-calendar"
    async with client:
        archive = await client.get(f"{url}/archive", headers=SIGNED_IN)
        raw = await client.get(f"{url}/file?path=README.md&raw=true", headers=SIGNED_IN)
        head = await client.head(f"{url}/archive", headers=SIGNED_IN)
        preview = await client.get(f"{url}/file?path=README.md", headers=SIGNED_IN)
    assert (
        archive.status_code,
        raw.status_code,
        head.status_code,
        preview.status_code,
    ) == (402, 402, 200, 200)
    assert not head.content
    assert preview.content == b"A server.\n"
    assert session.execute.await_count == 2
    transfer_metering._record_best_effort.assert_not_awaited()


def _push_params(**changed):
    """The index columns an admin push sends as query parameters."""
    params = {"name": "calendar", "group": "archipelago"}
    params.update(language="python", transport="http", **changed)
    return params


async def test_only_an_admin_may_push(client, monkeypatch):
    """A contributor is refused before any ingest."""
    ingest = AsyncMock()
    monkeypatch.setattr(mcp_catalog, "ingest_server", ingest)
    async with client:
        response = await client.post(
            "/mcp-catalog/servers",
            params=_push_params(),
            content=ARCHIVE,
            headers=SIGNED_IN,
        )
    assert response.status_code == 403
    ingest.assert_not_awaited()


async def test_an_admin_push_ingests_and_returns_the_fresh_row(
    client, session, monkeypatch
):
    """The push builds the entry from its parameters and rereads the upserted row."""
    ingest = AsyncMock(return_value=True)
    monkeypatch.setattr(mcp_catalog, "ingest_server", ingest)
    async with client:
        response = await client.post(
            "/mcp-catalog/servers",
            params=_push_params(tool_count=7, needs_credentials="false"),
            content=ARCHIVE,
            headers={"x-test-role": "admin"},
        )
    assert response.status_code == 201, response.text
    entry = ingest.await_args.args[2]
    assert (entry.slug, entry.tool_count, entry.needs_credentials) == (
        "archipelago-calendar",
        7,
        False,
    )
    assert ingest.await_args.args[3] == FILES
    assert session.get.await_args.kwargs == {"populate_existing": True}


async def test_a_push_the_credential_scan_refuses_is_unprocessable(client):
    """A refused archive answers 422 with the scan's reason."""
    archive = pack({"config.py": b'TOKEN = "ghp_' + b"a" * 36 + b'"\n'})
    async with client:
        response = await client.post(
            "/mcp-catalog/servers",
            params=_push_params(),
            content=archive,
            headers={"x-test-role": "admin"},
        )
    assert response.status_code == 422
    assert "Remove credentials" in response.json()["detail"]


async def test_a_push_whose_names_have_no_letter_or_digit_is_refused(client):
    """An empty slug would key every such push to one row."""
    async with client:
        response = await client.post(
            "/mcp-catalog/servers",
            params=_push_params(name="__", group="//"),
            content=ARCHIVE,
            headers={"x-test-role": "admin"},
        )
    assert response.status_code == 422


@pytest.mark.parametrize("path", ["/mcp-catalog", "/mcp-catalog/x/file"])
def test_catalogue_responses_stay_out_of_shared_caches(path):
    """Signed-in reads get the same private boundary as the harness pages."""
    from starlette.responses import Response

    request = Mock(url=SimpleNamespace(path=path), method="GET")
    response = _apply_private_cache_boundary(request, Response())
    assert response.headers["Cache-Control"] == "private, no-store"
