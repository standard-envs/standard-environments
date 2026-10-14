"""Public source routes preserve authentication, query binding and HTTP failures."""

from unittest.mock import ANY, AsyncMock

import httpx
import pytest

from ge_api.routers import harnesses
from ge_api.services.harness_sources import SourceTree
from ge_api.services.repo_sources import SourceUnavailable
from ge_api.testing import as_user

REVISION = "a" * 40
FILE_PARAMS = {"revision": REVISION, "path": "src/main.py"}


async def test_public_tree_binds_queries_and_serializes_source(client, monkeypatch):
    """Explicit refresh, view and revision reach the source service unchanged."""
    expected = SourceTree(
        kind="github",
        repository="https://github.com/openai/codex",
        revision=REVISION,
        paths=["src/main.py"],
        entrypoints=["src/main.py"],
        view="adapter",
        sizes={"src/main.py": 10},
    )
    source = AsyncMock(return_value=expected)
    monkeypatch.setattr(harnesses, "source_tree", source)
    response = await client.get(
        "/harnesses/codex/tree",
        params={"view": "adapter", "refresh": "true", "revision": REVISION},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 200, response.text
    assert response.json() == expected.model_dump()
    source.assert_awaited_once_with(ANY, "codex", "adapter", True, REVISION)


@pytest.mark.parametrize("raw", [False, True])
async def test_public_file_binds_queries_and_serves_plain_text(
    client, monkeypatch, raw
):
    """Source stays text with nosniff; only raw downloads get attachment headers."""
    content = b"print('<script>alert(1)</script>')\n"
    source = AsyncMock(return_value=content)
    monkeypatch.setattr(harnesses, "source_file", source)
    response = await client.get(
        "/harnesses/codex/file",
        params={**FILE_PARAMS, "view": "adapter", "raw": str(raw).lower()},
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 200, response.text
    assert response.content == content
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers.get("content-disposition") == (
        "attachment" if raw else None
    )
    source.assert_awaited_once_with(ANY, "codex", "adapter", REVISION, "src/main.py")


async def test_public_installed_tree_and_file_use_real_source_service(client):
    """An app request can browse shipped implementation bytes without GitHub mocks."""
    headers = as_user("dev-contributor")
    tree = await client.get("/harnesses/terminus-2/tree", headers=headers)
    assert tree.status_code == 200, tree.text
    body = tree.json()
    assert body["kind"] == "harbor"
    assert body["view"] == "original"
    path = "src/harbor/agents/terminus_2/terminus_2.py"
    response = await client.get(
        "/harnesses/terminus-2/file",
        params={"revision": body["revision"], "path": path},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert len(response.content) == body["sizes"][path]
    assert "class Terminus2" in response.text


@pytest.mark.parametrize("endpoint", ["tree", "file"])
async def test_public_sources_require_identity(client, monkeypatch, endpoint):
    """Invalid identities cannot invoke either public source service."""
    source = AsyncMock()
    monkeypatch.setattr(harnesses, f"source_{endpoint}", source)
    response = await client.get(
        f"/harnesses/codex/{endpoint}",
        params=FILE_PARAMS,
        headers=as_user("not-a-fixture-identity"),
    )
    assert response.status_code == 401
    source.assert_not_awaited()


@pytest.mark.parametrize(
    "endpoint,params",
    [
        ("tree", {"view": "invalid"}),
        ("file", {"path": "main.py"}),
        ("file", {**FILE_PARAMS, "raw": "invalid"}),
    ],
)
async def test_public_source_query_validation(client, monkeypatch, endpoint, params):
    """Malformed and missing query fields fail before any source operation."""
    source = AsyncMock()
    monkeypatch.setattr(harnesses, f"source_{endpoint}", source)
    response = await client.get(
        f"/harnesses/codex/{endpoint}",
        params=params,
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 422
    source.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["tree", "file"])
@pytest.mark.parametrize(
    "failure,status,detail",
    [
        (LookupError("Source is absent"), 404, "Source is absent"),
        (ValueError("Refused source path"), 422, "Refused source path"),
        (httpx.ConnectError("private upstream diagnostics"), 502, "unavailable"),
    ],
)
async def test_public_source_error_responses(
    client, monkeypatch, endpoint, failure, status, detail
):
    """Both route handlers translate service failures into safe HTTP responses."""
    monkeypatch.setattr(harnesses, f"source_{endpoint}", AsyncMock(side_effect=failure))
    response = await client.get(
        f"/harnesses/codex/{endpoint}",
        params=FILE_PARAMS,
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == status, response.text
    assert detail in response.json()["detail"]
    assert "private upstream diagnostics" not in response.text


async def test_public_tree_access_refusal(client, monkeypatch):
    """A service access refusal retains its forbidden status and reason."""
    monkeypatch.setattr(
        harnesses,
        "source_tree",
        AsyncMock(side_effect=SourceUnavailable("no-access", "Access revoked")),
    )
    response = await client.get(
        "/harnesses/codex/tree", headers=as_user("dev-contributor")
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "Access revoked"


@pytest.mark.parametrize("content", [b"\x00binary", b"\xff"])
async def test_public_file_refuses_non_text(client, monkeypatch, content):
    """Binary and invalid UTF-8 are refused at the HTTP response boundary."""
    monkeypatch.setattr(harnesses, "source_file", AsyncMock(return_value=content))
    response = await client.get(
        "/harnesses/codex/file", params=FILE_PARAMS, headers=as_user("dev-contributor")
    )
    assert response.status_code == 422
