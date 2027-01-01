"""Saved Eval library reads across the signed service boundary."""

from __future__ import annotations

import asyncio
import gzip
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import Message
from test_refinement_routes import OWNER, SERVICE_URL, STRANGER, World, _claim, world
from test_workflow_archive import Body

from ge_api import deps
from ge_api.routers import refinement
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings

__all__ = ["world"]

ROOT = "/refinement/eval-artifacts"
REV = "b" * 64
PACK = f"{ROOT}/state-packs/pack.v1"
ARCHIVE = f"{PACK}/archive?revision={REV}"


async def test_owner_page_forwards_only_artifact_filters(world: World) -> None:
    """A forged owner or a dropped cursor could return the wrong page."""
    page = {
        "format": 1,
        "items": [],
        "counts": {
            "eval-plans": 0,
            "edd": 0,
            "state-packs": 0,
            "eval-builds": 0,
            "total": 0,
        },
        "next": None,
    }
    world.answer = lambda _: httpx.Response(200, json=page)
    filters = {
        "section": "edd",
        "q": "x & y",
        "before": "WyIiLCJlZGQiLCJiIl0=",
        "limit": "2",
    }
    reply = await world.get(OWNER, ROOT, params={**filters, "owner": "forged"})

    assert (reply.status_code, reply.json()) == (200, page)
    (call,) = world.calls
    assert call.method == "GET"
    assert call.url.path == "/v1/eval-artifacts"
    assert dict(call.url.params) == filters
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["workflows"], claim["may_act"]) == (
        OWNER.user_id,
        OWNER.user_id,
        [],
        True,
    )


async def test_pack_manifest_and_preview_keep_both_tables_and_file_path(
    world: World,
) -> None:
    """The CLI needs both tables, and the preview selector must remain a query value."""
    path = "scenario/first & second.sh"
    entry = {"bytes": 2, "sha256": "a" * 64}
    manifest = {
        "section": "state-packs",
        "id": "pack.v1",
        "revision": REV,
        "files": {"initial_state/history.pack": entry},
        "scenario_files": {path: {**entry, "executable": True}},
    }
    preview = {
        "section": "state-packs",
        "id": "pack.v1",
        "revision": REV,
        "path": path,
        "size": 2,
        "binary": False,
        "text": "ls",
        "truncated": False,
        "withheld": False,
    }
    world.answer = lambda _: httpx.Response(200, json=manifest)
    detail = await world.get(OWNER, PACK)
    assert detail.json() == manifest
    world.answer = lambda _: httpx.Response(200, json=preview)
    query = {"path": path, "revision": REV}
    reply = await world.get(OWNER, f"{PACK}/file", params=query)
    assert reply.json() == preview
    one, file = world.calls
    url = SERVICE_URL + "/v1/eval-artifacts/state-packs/pack.v1"
    assert str(one.url) == url
    assert str(file.url.copy_with(query=None)) == url + "/file"
    assert dict(file.url.params) == query
    for call in world.calls:
        assert _claim(call)["owner"] == OWNER.user_id


@pytest.mark.parametrize(
    "path",
    [
        f"{ROOT}?section=other",
        f"{ROOT}?limit=0",
        f"{ROOT}?q=a%00b",
        f"{ROOT}/other/id",
        f"{ROOT}/edd/_leading",
        f"{ROOT}/edd/UPPER",
        f"{ROOT}/edd/%2E%2E",
        f"{ROOT}/eval-plans/a%3Fquery",
        f"{ROOT}/eval-builds/a%23tag/archive?revision={REV}",
        f"{PACK}/file?revision={REV}",
        f"{PACK}/file?path=a&revision=no",
        f"{PACK}/archive",
        f"{PACK}/archive?revision={'A' * 64}",
    ],
)
async def test_bad_selectors_stay_local(world: World, path: str) -> None:
    """Unsafe paths and malformed selectors must stay local."""
    reply = await world.get(OWNER, path)
    assert (reply.status_code, world.calls) == (422, [])
    assert isinstance(reply.json()["detail"], list)


@pytest.mark.parametrize(
    ("path", "status", "error"),
    [
        (f"{ROOT}?limit=501", 422, "bad_request"),
        (f"{ROOT}/edd/{'a' * 97}", 422, "bad_request"),
        (f"{ROOT}/edd/{'a' * 97}/file?path=x&revision={REV}", 422, "bad_request"),
        (f"{ROOT}/edd/{'a' * 97}/archive?revision={REV}", 422, "bad_request"),
        (f"{ROOT}?before=bad", 422, "bad_request"),
        (f"{ROOT}/eval-plans/p", 404, "not_found"),
        (f"{ROOT}/eval-builds/t", 409, "artifact_unavailable"),
        (f"{PACK}/file?revision={REV}&path=x", 409, "revision_changed"),
        (ROOT, 503, "unavailable"),
        (ARCHIVE, 404, "not_found"),
        (ARCHIVE, 409, "revision_changed"),
        (ARCHIVE, 503, "unavailable"),
    ],
)
async def test_owner_refusals_make_no_workflow_lookup(
    world: World, path: str, status: int, error: str
) -> None:
    """Refusals must survive proxying without looking up anyone else's artifacts."""
    world.answer = lambda _: httpx.Response(status, json={"error": error})
    reply = await world.get(STRANGER, path)
    assert reply.status_code == status
    if status == 422:
        assert isinstance(reply.json()["detail"], str)
    if status == 404:
        assert reply.json() == {"detail": "Eval artifact not found"}
    (call,) = world.calls
    expected = httpx.URL(path.replace(ROOT, "/v1/eval-artifacts"))
    assert call.url.path == expected.path
    assert sorted(call.url.params.multi_items()) == sorted(
        expected.params.multi_items()
    )
    assert _claim(call)["owner"] == STRANGER.user_id
    assert _claim(call)["workflows"] == []


async def test_archive_keeps_gzip_bytes_and_revision(world: World) -> None:
    """The archive carries the pinned gzip bytes and forbids caching."""
    data = gzip.compress(b"archive bytes")
    world.answer = lambda _: httpx.Response(200, stream=Body(data))
    reply = await world.get(OWNER, ARCHIVE)
    assert (reply.status_code, reply.content) == (200, data)
    assert reply.headers["content-type"] == "application/gzip"
    assert "no-store" in reply.headers["cache-control"]
    (call,) = world.calls
    assert (
        str(call.url)
        == SERVICE_URL
        + f"/v1/eval-artifacts/state-packs/pack.v1/archive?revision={REV}"
    )
    assert _claim(call)["owner"] == OWNER.user_id


def _app(world: World) -> FastAPI:
    """Mount the real authentication dependency and a recording transport."""
    app = FastAPI()
    app.include_router(refinement.router)
    app.state.api_settings = ApiSettings(**{"_env_file": None, **world.settings})
    app.state.refinement_service = RefinementService(
        app.state.api_settings, httpx.MockTransport(world._service)
    )
    return app


async def test_reads_require_login_and_service(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anonymous requests get a challenge and an unconfigured service stays hidden."""
    app = _app(world)
    services = Mock()
    services.identity.authenticate = AsyncMock(return_value=None)
    monkeypatch.setattr(deps, "get_services", lambda _: services)
    world.settings["refinement_service_url"] = ""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path in [ROOT, PACK, f"{PACK}/file?revision={REV}&path=x", ARCHIVE]:
            assert (await client.get(path)).status_code == 401
            assert (await world.get(OWNER, path)).status_code == 404
    assert world.calls == []


async def test_disconnect_closes_upstream_after_first_bytes(world: World) -> None:
    """Deliver bytes before EOF and release a stalled upstream on disconnect."""
    sent = Body(b"first", asyncio.Event().wait)
    world.answer = lambda _: httpx.Response(200, stream=sent)
    app = _app(world)
    app.dependency_overrides[deps.get_current_user] = lambda: OWNER
    chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        """Leave once the service has paused mid-stream."""
        await sent.waiting.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        """Keep the chunks already delivered."""
        if message["type"] == "http.response.body":
            chunks.append(message["body"])

    scope = {
        "type": "http",
        "method": "GET",
        "path": f"{PACK}/archive",
        "headers": [],
        "query_string": f"revision={REV}".encode(),
    }
    async with asyncio.timeout(0.8):
        await app(scope, receive, send)
    assert chunks == [b"first"]
    assert sent.closed


def test_artifact_clients_can_receive_refusal_sentences() -> None:
    """Generated clients must accept a refusal as well as field errors."""
    app = FastAPI()
    app.include_router(refinement.router)
    paths = app.openapi()["paths"]
    detail = f"{ROOT}/{{section}}/{{id}}"
    for path in (ROOT, detail, f"{detail}/file", f"{detail}/archive"):
        assert "content" not in paths[path]["get"]["responses"]["422"]
