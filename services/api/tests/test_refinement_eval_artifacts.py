"""Saved Eval library requests across the signed service boundary."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import logging
import tarfile
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import ClientDisconnect
from starlette.types import Message
from test_refinement_presses import Presses
from test_refinement_presses import world as presses
from test_refinement_routes import (
    AUDIENCE,
    GOOGLES_TOKEN,
    NOW,
    OWNER,
    SERVICE_URL,
    STRANGER,
    WORKFLOW,
    World,
    _claim,
    world,
)
from test_workflow_archive import Body

from ge_api import deps
from ge_api.db.tables.identity import ApiKey
from ge_api.routers import refinement
from ge_api.services import refinement_service
from ge_api.services.refinement_service import (
    NOT_ACCEPTED,
    UNAVAILABLE,
    RefinementService,
)
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Role

__all__ = ["presses", "world"]

ROOT = "/refinement/eval-artifacts"
REV = "b" * 64
PACK = f"{ROOT}/state-packs/pack.v1"
ITEM = f"{ROOT}/state-items/fixtures.v1"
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


async def test_owner_list_opts_into_state_items(world: World) -> None:
    """Targeted and expanded lists use the upstream's state-items count."""
    item = {"section": "state-items", "id": "fixtures.v1", "revision": REV}
    counts = dict.fromkeys(
        ("eval-plans", "edd", "state-packs", "eval-builds", "total"), 0
    )

    def list_items(call: httpx.Request) -> httpx.Response:
        """Expose the manual item only when the signed request opts in."""
        query = call.url.params
        included = query.get_list("include_sections")
        show = query.get("section") == "state-items" or "state-items" in included
        return httpx.Response(
            200,
            json={
                "format": 1,
                "items": [item] if show else [],
                "counts": {**counts, "state-items": 1, "total": 1} if show else counts,
                "next": None,
            },
        )

    world.answer = list_items
    default = await world.get(OWNER, ROOT)
    assert (default.status_code, default.json()["items"], default.json()["counts"]) == (
        200,
        [],
        counts,
    )
    for query in (
        "section=state-items",
        "include_sections=state-items",
        "include_sections=state-items&include_sections=state-items",
    ):
        reply = await world.get(OWNER, f"{ROOT}?{query}")
        assert (reply.status_code, reply.json()["items"]) == (200, [item])
        assert reply.json()["counts"] == {**counts, "state-items": 1, "total": 1}
        assert world.calls[-1].url.query.decode() == query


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


REQUEST = {"request_id": "92869790-1d58-4e0b-aa69-8b696977a42c"}
TASK = "cd14d2fa-f954-5a59-9c54-2d8aba279e27"
PLAN = f"{ROOT}/eval-plans/plan_1/save"
EDD = f"{ROOT}/edd/board_1-a/save"
BUILD = f"{ROOT}/eval-builds/{TASK}/save"
DELETE = f"{PACK}/delete"
DRAFT = {**REQUEST, "expected_version": 0}
REMOVE = {**REQUEST, "confirm": True, "expected_version": REV}
WRITES: list[tuple[str, dict[str, Any]]] = [
    (PLAN, DRAFT),
    (EDD, REQUEST),
    (BUILD, REQUEST),
    (DELETE, REMOVE),
]
TOLD = ["call", f"notify refinement_evals:{OWNER.user_id}", "commit"]


@pytest.mark.parametrize(
    ("path", "body", "receipt"),
    [
        (PLAN, DRAFT, {"section": "eval-plans", "id": "plan_1", "revision": REV}),
        (EDD, REQUEST, {"section": "edd", "id": "board_1-a", "revision": REV}),
        (
            EDD,
            {
                **REQUEST,
                "artifact_id": "copy.v2",
                "include_scaffold": False,
                "port_base": None,
            },
            {"section": "edd", "id": "copy.v2", "revision": REV},
        ),
        *(
            (
                EDD,
                {**REQUEST, "artifact_id": None, "port_base": port},
                {"section": "edd", "id": "board_1-a", "revision": REV},
            )
            for port in (1024, 64500)
        ),
        (BUILD, REQUEST, {"section": "eval-builds", "id": TASK, "revision": REV}),
        (
            DELETE,
            REMOVE,
            {
                "section": "state-packs",
                "id": "pack.v1",
                "revision": REV,
                "blobs_removed": 1,
                "freed_bytes": 40,
            },
        ),
    ],
)
@pytest.mark.parametrize("changed", [True, False])
async def test_owner_writes(
    presses: Presses,
    path: str,
    body: dict[str, Any],
    receipt: dict[str, Any],
    changed: bool,
) -> None:
    """Refresh only the signed owner, even without a change header."""
    headers = {"X-Refinement-Changed": "evals"} if changed else {}
    presses.answer = lambda _: httpx.Response(200, json=receipt, headers=headers)
    reply = await presses.press(OWNER, path, body)

    assert (reply.status_code, reply.json()) == (200, receipt)
    (call,) = presses.calls
    assert (call.method, str(call.url)) == (
        "POST",
        SERVICE_URL + path.replace("/refinement/", "/v1/"),
    )
    assert json.loads(call.content) == body
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [],
    )
    assert presses.store.log == TOLD


async def test_save_choices_and_revision_alias(presses: Presses) -> None:
    """Preserve an explicit null pack and normalize both aliases."""
    choices = {
        **DRAFT,
        "artifact_id": "plan.v2",
        "gym_id": "shop",
        "world": "invented",
        "include_scaffold": False,
    }
    presses.answer = lambda _: httpx.Response(
        200, json={"section": "eval-plans", "id": "plan.v2", "revision": REV}
    )
    await presses.press(OWNER, PLAN, {**choices, "state_pack": "pack.v1"})
    await presses.press(OWNER, PLAN, {**choices, "state_pack_id": None})
    await presses.press(OWNER, DELETE, {**REQUEST, "confirm": True, "revision": REV})
    assert [json.loads(call.content) for call in presses.calls] == [
        {**choices, "state_pack_id": "pack.v1"},
        {**choices, "state_pack_id": None},
        REMOVE,
    ]


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_writes_require_browser_session(
    presses: Presses, path: str, body: dict[str, Any]
) -> None:
    """A key, an anonymous browser and a disabled service must not reach a write."""
    app = _app(presses)
    app.state.services = presses.services
    app.state.services.identity = Mock(authenticate=AsyncMock(return_value=None))
    app.dependency_overrides[deps.get_session] = lambda: presses.store
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.post(path, json=body)).status_code == 401
    key = await presses.press(OWNER, path, body, Authorization="Bearer se_live")
    assert key.status_code == 403
    presses.settings["refinement_service_url"] = ""
    assert (await presses.press(OWNER, path, body)).status_code == 404
    assert presses.store.log == []


async def test_invalid_writes_stay_local(presses: Presses) -> None:
    """Reject unsafe paths, coerced values, ambiguous revisions and extra fields."""
    app = _app(presses)
    app.state.services = presses.services
    app.dependency_overrides[deps.get_session] = lambda: presses.store
    app.dependency_overrides[deps.get_current_user] = lambda: OWNER
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for board_id in ("bad.name", "Upper", "-lead", "a%23tag"):
            path = EDD.replace("board_1-a", board_id)
            assert (await client.post(path, json=REQUEST)).status_code == 404
        for path, body in [
            (PLAN.replace("plan_1", "bad.name"), DRAFT),
            (PLAN.replace("plan_1", "a%23tag"), DRAFT),
            (BUILD.replace(TASK, "bad"), REQUEST),
            (DELETE.replace("pack.v1", "_bad"), REMOVE),
            (DELETE.replace("state-packs", "other"), REMOVE),
            (PLAN, REQUEST),
            (PLAN, {**DRAFT, "expected_version": -1}),
            (PLAN, {**DRAFT, "expected_version": True}),
            (PLAN, {**DRAFT, "world": "unknown"}),
            (PLAN, {**DRAFT, "include_scaffold": "false"}),
            (PLAN, {**DRAFT, "state_pack": "one", "state_pack_id": "two"}),
            (EDD, {**REQUEST, "include_scaffold": "false"}),
            (EDD, {**REQUEST, "artifact_id": 42}),
            *(
                (EDD, {**REQUEST, "port_base": port})
                for port in (1023, 64501, 1024.5, "1024")
            ),
            (DELETE, {**REMOVE, "revision": REV}),
            (DELETE, {**REMOVE, "expected_version": REV.upper()}),
            (DELETE, {**REMOVE, "expected_version": "a"}),
            *(
                (DELETE, {**REMOVE, "confirm": value})
                for value in (False, 1, 1.0, "true")
            ),
            *((route, {**sent, "owner": "someone"}) for route, sent in WRITES),
            *((route, {**sent, "request_id": "bad"}) for route, sent in WRITES),
        ]:
            response = await client.post(path, json=body)
            assert response.status_code == 422, (path, body)
            assert isinstance(response.json()["detail"], list)
    assert presses.store.log == []


@pytest.mark.parametrize(("path", "body"), WRITES)
@pytest.mark.parametrize("changed", [True, False])
async def test_unreadable_success_refreshes_once(
    presses: Presses, path: str, body: dict[str, Any], changed: bool
) -> None:
    """A stored change may have lost its receipt."""
    headers = {"X-Refinement-Changed": "evals"} if changed else {}
    presses.answer = lambda _: httpx.Response(200, content=b"{", headers=headers)
    reply = await presses.press(OWNER, path, body)
    assert (reply.status_code, reply.json()) == (503, {"detail": UNAVAILABLE})
    assert presses.store.log == TOLD


@pytest.mark.parametrize(("path", "body"), WRITES)
async def test_write_refusals(
    presses: Presses, path: str, body: dict[str, Any]
) -> None:
    """Distinguish missing resources, bad requests and storage outages."""
    app = _app(presses)
    app.state.services = presses.services
    app.dependency_overrides[deps.get_session] = lambda: presses.store
    app.dependency_overrides[deps.get_current_user] = lambda: STRANGER
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for status, error, detail in [
            (404, "not_found", "Eval artifact not found"),
            (409, "request_conflict", "request_conflict"),
            (409, "artifact_in_use", "artifact_in_use"),
            (409, "artifact_unavailable", "artifact_unavailable"),
            (409, "revision_changed", "revision_changed"),
            (409, "unknown", NOT_ACCEPTED),
            (422, "bad_request", NOT_ACCEPTED),
            (503, "unavailable", UNAVAILABLE),
        ]:
            response = httpx.Response(status, json={"error": error})
            presses.answer = lambda _, reply=response: reply
            answer = await client.post(path, json=body)
            assert (answer.status_code, answer.json()) == (status, {"detail": detail})
            assert _claim(presses.calls[-1])["owner"] == STRANGER.user_id
    assert [event for event in presses.store.log if event != "call"] == [
        f"notify refinement_evals:{STRANGER.user_id}",
        "commit",
    ]


@pytest.mark.parametrize(
    ("summary", "shown"),
    [
        (None, NOT_ACCEPTED),
        ("/private/value", NOT_ACCEPTED),
        ("Reload the draft.", "Reload the draft."),
    ],
)
async def test_stale_plan_keeps_version(
    presses: Presses, summary: str | None, shown: str
) -> None:
    """The editor needs a revision number without private service details."""
    conflict = {"error": "newer_version", "version": 7}
    sent = {**conflict, "summary": summary} if summary else conflict
    presses.answer = lambda _: httpx.Response(409, json=sent)
    reply = await presses.press(OWNER, PLAN, DRAFT)
    assert (reply.status_code, reply.json()) == (
        409,
        {"detail": {**conflict, "summary": shown}},
    )
    assert presses.store.log == ["call"]


def test_write_clients_accept_conflicts_and_both_validation_forms() -> None:
    """Document both sentence and structured conflicts."""
    app = FastAPI()
    app.include_router(refinement.router)
    paths = app.openapi()["paths"]
    for suffix in (
        "eval-plans/{plan_id}/save",
        "edd/{board_id}/save",
        "eval-builds/{task_id}/save",
        "{section}/{id}/delete",
    ):
        assert f"{ROOT}/{suffix}" in paths
        responses = paths[f"{ROOT}/{suffix}"]["post"]["responses"]
        assert {"401", "403", "404", "409", "422", "503"} <= responses.keys()
        assert "content" not in responses["422"]
        schema = responses["409"]["content"]["application/json"]["schema"]
        choices = schema["properties"]["detail"]["oneOf"]
        assert {item["type"] for item in choices} == {"object", "string"}
        structured = next(item for item in choices if item["type"] == "object")
        assert structured["properties"]["version"]["type"] == "integer"


SAVE_PACK = f"{PACK}/save?request_id={REQUEST['request_id']}"
SAVE_ITEMS = f"{ITEM}/save?request_id={REQUEST['request_id']}"
RECEIPT = {"section": "state-packs", "id": "pack.v1", "revision": REV}
UPLOADS = f"{PACK}/uploads"
UPLOAD_ID = "154550c0-8bd4-488e-9def-a8815fcbd0ad"
OPEN_UPLOAD = f"{UPLOADS}?request_id={REQUEST['request_id']}"
TARGET_UPLOAD = f"{UPLOADS}/{UPLOAD_ID}/target?request_id={REQUEST['request_id']}"
FINALIZE_UPLOAD = f"{UPLOADS}/{UPLOAD_ID}/finalize"
CANCEL_UPLOAD = f"{UPLOADS}/{UPLOAD_ID}/cancel"


def _upload_client(presses: Presses) -> httpx.AsyncClient:
    """Run binary POSTs through the role checks with a simulated identity."""
    app = _app(presses)
    app.state.services = presses.services
    presses.services.settings.identity.backend = "oidc"
    presses.services.identity = Mock(authenticate=AsyncMock(return_value=OWNER))
    app.dependency_overrides[deps.get_session] = lambda: presses.store
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Content-Type": "application/gzip"},
    )


async def test_save_pack_streams_as_owner(presses: Presses) -> None:
    """Forward bytes and UUID under an acting owner claim, then refresh once."""
    data = gzip.compress(b"\x00\xffstate")
    presses.answer = lambda _: httpx.Response(
        200, json=RECEIPT, headers={"X-Refinement-Changed": "evals"}
    )
    async with _upload_client(presses) as client:
        reply = await client.post(SAVE_PACK + "&owner=other", content=data)
    assert reply.status_code == 200
    assert reply.json() == RECEIPT
    (call,) = presses.calls
    assert (call.method, str(call.url)) == (
        "POST",
        SERVICE_URL + SAVE_PACK.replace("/refinement/", "/v1/"),
    )
    assert call.headers["content-type"] == "application/gzip"
    assert call.headers["transfer-encoding"] == "chunked"
    assert call.content == data
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [],
    )
    assert presses.store.log == TOLD


async def test_save_items_streams_as_owner(presses: Presses) -> None:
    """A manual fixture save forwards the gzip and signs for the session owner."""
    path = "items/rows.csv"
    rows = b"id,name\n1,fixture\n"
    manifest = {
        "schema_version": 1,
        "section": "state-items",
        "id": "fixtures.v1",
        "privacy": {"redacted": True},
        "files": {
            path: {"bytes": len(rows), "sha256": hashlib.sha256(rows).hexdigest()}
        },
    }
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        for name, data in [
            ("artifact.json", json.dumps(manifest).encode()),
            (path, rows),
        ]:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    receipt = {"section": "state-items", "id": "fixtures.v1", "revision": REV}
    presses.answer = lambda _: httpx.Response(
        200, json=receipt, headers={"X-Refinement-Changed": "evals"}
    )
    async with _upload_client(presses) as client:
        reply = await client.post(SAVE_ITEMS + "&owner=other", content=body.getvalue())
    assert (reply.status_code, reply.json()) == (200, receipt)
    (call,) = presses.calls
    assert (call.method, str(call.url)) == (
        "POST",
        SERVICE_URL + SAVE_ITEMS.replace("/refinement/", "/v1/"),
    )
    assert call.headers["content-type"] == "application/gzip"
    assert call.headers["transfer-encoding"] == "chunked"
    assert call.content == body.getvalue()
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [],
    )
    assert presses.store.log == TOLD


def test_direct_pack_openapi_describes_conflict_recovery() -> None:
    """OpenAPI clients can read the digest and length needed to request a target."""
    app = FastAPI()
    app.include_router(refinement.router)
    paths = app.openapi()["paths"]
    base = f"{ROOT}/state-packs/{{pack_id}}/uploads"
    for suffix in (
        "",
        "/{upload_id}/target",
        "/{upload_id}/finalize",
        "/{upload_id}/cancel",
    ):
        conflict = paths[base + suffix]["post"]["responses"]["409"]
        assert "application/json" in conflict.get("content", {})
        schema = conflict["content"]["application/json"]["schema"]
        assert schema["required"] == ["detail"]
        variants = schema["properties"]["detail"]["oneOf"]
        assert {variant["type"] for variant in variants} == {"string", "object"}
        recovery = next(variant for variant in variants if variant["type"] == "object")
        assert set(recovery["required"]) == {"error", "needed"}
        assert recovery["properties"]["error"]["const"] == "upload_incomplete"
        needed = recovery["properties"]["needed"]
        assert needed["type"] == "array"
        assert set(needed["items"]["required"]) == {"sha256", "bytes"}
        assert needed["items"]["properties"] == {
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "bytes": {"type": "integer", "minimum": 0},
        }


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (OPEN_UPLOAD, {"schema": 1, "id": "pack.v1"}),
        (TARGET_UPLOAD, {"sha256": REV}),
        (FINALIZE_UPLOAD, REQUEST),
        (CANCEL_UPLOAD, REQUEST),
    ],
)
async def test_direct_pack_controls_refuse_workflow_keys(
    presses: Presses, path: str, body: dict[str, Any]
) -> None:
    """A workflow's push key cannot operate on the owner's State Pack library."""
    presses.store.rows.append(
        ApiKey(
            prefix="0123456789ac",
            user_id=OWNER.user_id,
            salt="salt",
            key_hash="hash",
            created_at=NOW,
            workflow_id=WORKFLOW,
        )
    )
    async with _upload_client(presses) as client:
        reply = await client.post(
            path,
            headers={
                "Authorization": "Bearer se_0123456789ac.test",
                "Content-Type": "application/json",
            },
            json=body,
        )
    assert reply.status_code == 403
    assert reply.json()["detail"] == "Use a personal API key with push access"


async def test_direct_pack_open_keeps_raw_bytes_and_signs_the_session_owner(
    presses: Presses,
) -> None:
    """Leave duplicate keys in the original metadata for the companion to reject."""
    raw = b'{"id":"pack.v1","id":"duplicate"}'
    manifest = raw.ljust(1024**2, b" ")

    async def chunks() -> AsyncIterator[bytes]:
        """Send exactly 1 MiB without declaring the content length."""
        yield manifest[:40]
        yield manifest[40:]

    presses.answer = lambda _: httpx.Response(422, json={"error": "bad_request"})
    async with _upload_client(presses) as client:
        reply = await client.post(
            OPEN_UPLOAD + "&owner=other",
            content=chunks(),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
    assert (reply.status_code, reply.json()) == (422, {"detail": "bad_request"})
    (call,) = presses.calls
    assert str(call.url) == SERVICE_URL + OPEN_UPLOAD.replace("/refinement/", "/v1/")
    assert call.headers["content-type"] == "application/json"
    assert (
        call.headers["x-serverless-authorization"]
        == f"Bearer {GOOGLES_TOKEN} for {AUDIENCE}"
    )
    assert call.content == manifest
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [],
    )
    assert presses.store.log == ["call"]


async def test_direct_pack_target_checks_personal_key_and_never_caches_url(
    presses: Presses,
) -> None:
    """Only a live personal key can get the signed PUT, and it stays out of caches."""
    row = ApiKey(
        prefix="0123456789ab",
        user_id=OWNER.user_id,
        salt="salt",
        key_hash="hash",
        created_at=NOW,
    )
    presses.store.rows.append(row)
    target = {
        "sha256": REV,
        "bytes": 17,
        "method": "PUT",
        "url": "https://storage.googleapis.com/b/staged?X-Goog-Signature=fixture",
        "headers": {"Content-Type": "application/octet-stream"},
        "expires_at": "2027-01-02T01:00:00Z",
    }
    presses.answer = lambda _: httpx.Response(
        200, json=target, headers={"X-Refinement-Changed": "evals"}
    )
    async with _upload_client(presses) as client:
        headers = {
            "Authorization": "Bearer se_0123456789ab.test",
            "Content-Type": "application/json",
        }
        reply = await client.post(TARGET_UPLOAD, json={"sha256": REV}, headers=headers)
        assert (reply.status_code, reply.json()) == (200, target)
        assert reply.headers["cache-control"] == "no-store"
        row.revoked_at = NOW
        assert (
            await client.post(TARGET_UPLOAD, json={"sha256": REV}, headers=headers)
        ).status_code == 403
    (call,) = presses.calls
    assert str(call.url) == SERVICE_URL + TARGET_UPLOAD.replace("/refinement/", "/v1/")
    assert json.loads(call.content) == {"sha256": REV}
    assert "authorization" not in call.headers
    assert _claim(call)["owner"] == OWNER.user_id
    assert TOLD[1] not in presses.store.log


async def test_direct_pack_controls_hide_disabled_refinement(presses: Presses) -> None:
    """An unconfigured service is hidden before claims or metadata transit."""
    presses.settings["refinement_service_url"] = ""
    async with _upload_client(presses) as client:
        reply = await client.post(
            OPEN_UPLOAD, content=b"{}", headers={"Content-Type": "application/json"}
        )
    assert reply.status_code == 404
    assert presses.calls == []


async def test_direct_pack_open_rejects_oversize_and_disconnect_before_forwarding(
    presses: Presses,
) -> None:
    """A truncated upload or an oversized body must never reserve a session."""
    block = b"x" * 1024**2

    async def too_large() -> AsyncIterator[bytes]:
        """Exceed the cap partway through a lengthless upload."""
        yield block
        yield b"x"
        pytest.fail("read after reaching the upload limit")

    async def disconnected() -> AsyncIterator[bytes]:
        """Stop sending the manifest before the last chunk."""
        yield b'{"id":'
        raise ClientDisconnect

    async with _upload_client(presses) as client:
        json_headers = {"Content-Type": "application/json"}
        declared = {"Content-Length": str(len(block) + 1), **json_headers}
        cases: list[tuple[bytes | AsyncIterator[bytes], dict[str, str], int]] = [
            (b"{}", {}, 422),
            (b"{}", declared, 413),
            (too_large(), json_headers, 413),
            (disconnected(), json_headers, 422),
        ]
        for content, headers, expected in cases:
            reply = await client.post(OPEN_UPLOAD, content=content, headers=headers)
            assert reply.status_code == expected
    assert presses.calls == []


async def test_direct_pack_finalize_announces_commit_once_and_allows_replay(
    presses: Presses,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wait past the ordinary deadline and refresh after a new commit."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0)
    replies = iter(
        [
            httpx.Response(
                200, json=RECEIPT, headers={"X-Refinement-Changed": "evals"}
            ),
            httpx.Response(200, json=RECEIPT),
        ]
    )

    async def answer(_: httpx.Request) -> httpx.Response:
        """Yield to the ordinary deadline if the call incorrectly applies it."""
        await asyncio.sleep(0)
        return next(replies)

    presses.answer = answer
    async with _upload_client(presses) as client:
        for _ in range(2):
            reply = await client.post(
                FINALIZE_UPLOAD,
                json=REQUEST,
                headers={"Content-Type": "application/json"},
            )
            assert (reply.status_code, reply.json()) == (200, RECEIPT)
    assert [json.loads(call.content) for call in presses.calls] == [REQUEST, REQUEST]
    assert presses.store.log == [*TOLD, "call"]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (409, "artifact_conflict"),
        (409, "upload_expired"),
        (409, "artifact_unavailable"),
        (409, "request_conflict"),
        (409, "artifact_in_use"),
        (413, "archive_too_large"),
        (422, "bad_request"),
        (503, "unavailable"),
    ],
)
async def test_direct_pack_control_refusal_preserves_safe_code(
    presses: Presses,
    status: int,
    code: str,
) -> None:
    """An upstream refusal carries the code without copying URLs or summary text."""
    presses.answer = lambda _: httpx.Response(
        status, json={"error": code, "summary": "private signed URL", "url": "private"}
    )
    async with _upload_client(presses) as client:
        reply = await client.post(
            CANCEL_UPLOAD, json=REQUEST, headers={"Content-Type": "application/json"}
        )
    assert (reply.status_code, reply.json()) == (status, {"detail": code})
    assert presses.store.log == ["call"]


async def test_direct_pack_incomplete_returns_only_retargetable_digests(
    presses: Presses,
) -> None:
    """Expose the missing set for retry without arbitrary upstream fields."""
    needed = {"sha256": REV, "bytes": 17}
    presses.answer = lambda _: httpx.Response(
        409,
        json={
            "error": "upload_incomplete",
            "needed": [
                {**needed, "url": "private"},
                {"sha256": "private", "bytes": 8},
                {"sha256": "a" * 64, "bytes": True},
                {"sha256": "c" * 64, "bytes": -1},
            ],
        },
    )
    async with _upload_client(presses) as client:
        reply = await client.post(
            FINALIZE_UPLOAD, json=REQUEST, headers={"Content-Type": "application/json"}
        )
    assert (reply.status_code, reply.json()) == (
        409,
        {"detail": {"error": "upload_incomplete", "needed": [needed]}},
    )
    assert presses.store.log == ["call"]


async def test_direct_pack_transport_failure_is_redacted_and_only_finalize_notifies(
    presses: Presses,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lost finalize reply can follow a commit, while a lost target cannot."""
    secret = "https://storage.googleapis.com/b/staged?X-Goog-Signature=fixture"

    def fail(request: httpx.Request) -> httpx.Response:
        """Simulate a reply lost at the signed service boundary."""
        raise httpx.ReadError(secret, request=request)

    presses.answer = fail
    with caplog.at_level(logging.ERROR):
        async with _upload_client(presses) as client:
            for path, body in [
                (TARGET_UPLOAD, {"sha256": REV}),
                (FINALIZE_UPLOAD, REQUEST),
            ]:
                reply = await client.post(
                    path, json=body, headers={"Content-Type": "application/json"}
                )
                assert (reply.status_code, reply.json()) == (
                    503,
                    {"detail": UNAVAILABLE},
                )
    assert presses.store.log == ["call", *TOLD]
    assert "ReadError" in caplog.text
    assert secret not in caplog.text


async def test_pack_upload_requires_personal_write_key_or_session(
    presses: Presses,
) -> None:
    """A key must be active, personal and authorized to push."""
    presses.answer = lambda _: httpx.Response(200, json=RECEIPT)
    personal = ApiKey(
        prefix="0123456789ab",
        user_id=OWNER.user_id,
        salt="salt",
        key_hash="hash",
        created_at=NOW,
    )
    scoped = ApiKey(
        prefix="0123456789ac",
        user_id=OWNER.user_id,
        salt="salt",
        key_hash="hash",
        created_at=NOW,
        workflow_id=WORKFLOW,
    )
    presses.store.rows.extend([personal, scoped])
    async with _upload_client(presses) as client:
        auth = presses.services.identity.authenticate
        key = {"Authorization": "Bearer se_0123456789ab.test"}
        mapped = {"Authorization": "Bearer se_0123456789ac.test"}
        auth.return_value = None
        assert (await client.post(SAVE_PACK)).status_code == 401
        auth.return_value = OWNER.model_copy(update={"role": Role.LAB})
        assert (await client.post(SAVE_PACK, headers=key)).status_code == 403
        auth.return_value = OWNER
        assert (await client.post(SAVE_PACK, headers=mapped)).status_code == 403
        assert (await client.post(f"{PACK}/save", headers=mapped)).status_code == 403
        assert (await client.post(f"{PACK}/save", headers=key)).status_code == 422
        reply = await client.post(
            SAVE_PACK, headers=key, content=gzip.compress(b"pack")
        )
        assert reply.status_code == 200
        assert (
            await client.post(SAVE_ITEMS, headers=key, content=gzip.compress(b"items"))
        ).status_code == 403
        # A revoked key stays unusable after its workflow mapping is cleared.
        scoped.workflow_id, scoped.revoked_at = None, NOW
        assert (await client.post(SAVE_PACK, headers=mapped)).status_code == 403
    (call,) = presses.calls
    assert _claim(call)["owner"] == OWNER.user_id
    assert "authorization" not in call.headers
    assert presses.store.log.count(TOLD[1]) == 1


@pytest.mark.parametrize(("base", "save"), [(PACK, SAVE_PACK), (ITEM, SAVE_ITEMS)])
async def test_state_upload_checks_headers_and_counts_the_stream(
    presses: Presses,
    base: str,
    save: str,
) -> None:
    """Reject bad selectors and headers, then stop on the first excess byte."""
    limit = 16 * 1024**2
    block = bytes(1024**2)

    async def chunks() -> AsyncIterator[bytes]:
        """Omit the content length and exceed the limit across chunks."""
        for _ in range(16):
            yield block
        yield b"x"
        pytest.fail("read past the excess byte")

    async def interrupted() -> AsyncIterator[bytes]:
        """Simulate a client disconnect during the upload."""
        yield block
        raise ClientDisconnect

    async with _upload_client(presses) as client:
        for path in [
            f"{base}/save",
            f"{base}/save?request_id=no",
            save.replace(base, f"{base.rsplit('/', 1)[0]}/BAD"),
        ]:
            assert (await client.post(path)).status_code == 422
        assert (
            await client.post(save, headers={"content-type": "application/json"})
        ).status_code == 422
        assert (
            await client.post(save, headers={"content-length": str(limit + 1)})
        ).status_code == 413
        assert (await client.post(save, content=chunks())).status_code == 413
        assert (await client.post(save, content=interrupted())).status_code == 422
        assert presses.calls == []
        presses.answer = lambda _: httpx.Response(200, json=RECEIPT)
        assert (await client.post(save, content=bytes(limit))).status_code == 200


async def test_pack_upload_refusals_and_unreadable_receipt(presses: Presses) -> None:
    """Keep error codes, hide private text and refresh uncertain writes."""
    async with _upload_client(presses) as client:
        for code, error in [
            (401, "claim_refused"),
            (403, "owner_only"),
            (404, "not_found"),
            (409, "request_conflict"),
            (409, "artifact_unavailable"),
            (409, "artifact_in_use"),
            (409, "revision_changed"),
            (413, "archive_too_large"),
            (422, "bad_request"),
            (503, "unavailable"),
        ]:
            response = httpx.Response(
                code, json={"error": error, "summary": "/private/value"}
            )
            presses.answer = lambda _, reply=response: reply
            refusal = await client.post(SAVE_PACK, content=b"body")
            assert refusal.status_code == code
            assert "/private" not in refusal.text
            if code == 409:
                assert refusal.json() == {"detail": error}
            if code == 404:
                assert refusal.json() == {"detail": "Eval artifact not found"}
        assert presses.store.log.count(TOLD[1]) == 1
        presses.store.log.clear()
        presses.answer = lambda _: httpx.Response(200, content=b"{")
        reply = await client.post(SAVE_PACK, content=b"body")
        assert reply.status_code == 503
        assert presses.store.log == TOLD
