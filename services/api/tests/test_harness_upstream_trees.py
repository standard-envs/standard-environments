"""An upstream tree is stored once per exact commit and read back after a restart."""

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import HarnessUpstreamTree
from ge_api.services import harness_sources, harness_upstream
from ge_cli_core.harness_package import SourceBudgetExceeded

HEAD = "d" * 40
LS_REFS_HEAD_REQUEST = b"0014command=ls-refs\n00010014ref-prefix HEAD\n0000"


def pkt_line(payload: bytes) -> bytes:
    """Encode one Git pkt-line with its four-byte lowercase hex length prefix."""
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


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


async def stored_rows(sessions: async_sessionmaker) -> int:
    """Count the committed tree rows, read through a fresh session."""
    async with sessions() as session:
        rows = await session.scalar(
            sa.select(sa.func.count()).select_from(HarnessUpstreamTree)
        )
    return rows or 0


@pytest.mark.anyio
async def test_head_commit_uses_git_protocol_v2_ls_refs():
    """HEAD resolves via direct Git protocol v2 ls-refs POST without a v1 GET."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Verify direct protocol v2 ls-refs request and return a pkt-line HEAD."""
        assert request.method == "POST"
        assert (
            str(request.url)
            == "https://github.com/openclaw/openclaw.git/git-upload-pack"
        )
        assert request.headers["Git-Protocol"] == "version=2"
        assert (
            request.headers["Content-Type"] == "application/x-git-upload-pack-request"
        )
        assert request.content == LS_REFS_HEAD_REQUEST
        return httpx.Response(
            200, content=pkt_line(f"{HEAD} HEAD\n".encode()) + b"0000"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await harness_upstream.head_commit(client, "openclaw/openclaw") == HEAD


@pytest.mark.anyio
async def test_head_commit_matches_exact_head_with_attributes_and_other_refs():
    """Prefix siblings like HEAD2 are ignored and ref attributes on HEAD are allowed."""
    other = "e" * 40
    body = (
        pkt_line(f"{other} HEAD2\n".encode())
        + pkt_line(f"{HEAD} HEAD symref-target:refs/heads/main\n".encode())
        + b"0000"
    )

    def handle(request: httpx.Request) -> httpx.Response:
        """Return a valid ls-refs response with a sibling ref and HEAD attributes."""
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await harness_upstream.head_commit(client, "org/repo") == HEAD


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        b"0000",
        pkt_line(f"{HEAD} HEAD2\n".encode()) + b"0000",
        pkt_line(b"ERR repository not found\n") + b"0000",
    ],
    ids=["flush-only", "other-ref-only", "err-pkt"],
)
async def test_head_commit_rejects_missing_head(body: bytes):
    """A well-framed ls-refs response without an exact HEAD ref raises ValueError."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Return a well-framed pkt-line stream containing no HEAD ref."""
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match="Upstream did not advertise HEAD"):
            await harness_upstream.head_commit(client, "org/repo")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"003",
        b"zzzz",
        b" 004",
        b"+004",
        b"00010000",
        b"00020000",
        b"0003",
        f"0032{HEAD} HE".encode(),
        pkt_line(f"{HEAD} HEAD\n".encode()),
        pkt_line(f"{HEAD} HEAD\n".encode()) + b"0000extra",
        pkt_line(f"{'A' * 40} HEAD\n".encode()) + b"0000",
        pkt_line(f"{'a' * 39} HEAD\n".encode()) + b"0000",
        pkt_line(b"unborn HEAD\n") + b"0000",
        pkt_line(f"{HEAD} HEAD\n".encode())
        + pkt_line(f"{'e' * 40} HEAD\n".encode())
        + b"0000",
    ],
    ids=[
        "empty",
        "short-prefix",
        "non-hex-prefix",
        "space-prefix",
        "sign-prefix",
        "delim-pkt",
        "response-end-pkt",
        "length-three",
        "truncated-payload",
        "missing-flush",
        "trailing-after-flush",
        "uppercase-sha",
        "short-sha",
        "unborn-head",
        "duplicate-head",
    ],
)
async def test_head_commit_rejects_malformed_pkt_line(body: bytes):
    """Malformed pkt-line framing, missing flush, or invalid HEAD SHAs fail."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Return malformed or invalid ls-refs response bytes."""
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError):
            await harness_upstream.head_commit(client, "org/repo")


@pytest.mark.anyio
async def test_head_commit_rejects_oversized_response(monkeypatch):
    """Responses exceeding the HEAD read budget fail with SourceBudgetExceeded."""
    monkeypatch.setattr(harness_upstream, "MAX_HEAD_BYTES", 16)
    body = pkt_line(f"{HEAD} HEAD\n".encode()) + b"0000"

    def handle(request: httpx.Request) -> httpx.Response:
        """Return a response larger than the configured read limit."""
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(SourceBudgetExceeded):
            await harness_upstream.head_commit(client, "org/repo")


@pytest.mark.anyio
async def test_head_commit_propagates_http_error():
    """Upstream HTTP errors propagate as httpx.HTTPError so routes return 502."""

    def handle(request: httpx.Request) -> httpx.Response:
        """Return an upstream 503 response."""
        return httpx.Response(503, content=b"unavailable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await harness_upstream.head_commit(client, "org/repo")
