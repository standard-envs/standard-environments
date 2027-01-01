"""Owner-only EDD proxy routes: claims, board ids, and who is told of a change."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from test_refinement_presses import Presses
from test_refinement_routes import OWNER, SERVICE_URL, SHAREE, _claim, _Google

from ge_api import deps
from ge_api.routers import refinement_edd
from ge_api.services import refinement_service
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

BOARD = "board-1"
ONE = f"/refinement/edd/boards/{BOARD}"
BRIEF = f"{ONE}/brief"
DOCUMENT = {"id": BOARD, "name": "Nightly"}


class Boards(Presses):
    """The app with the EDD router mounted over the same mocked service."""

    async def ask(
        self,
        method: str,
        path: str,
        body: Any = None,
        who: Any = OWNER,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """What one person's browser gets for one EDD call."""
        settings = ApiSettings(**self.settings)
        app = FastAPI()
        app.include_router(refinement_edd.router)
        app.state.api_settings = settings
        app.state.services = self.services
        app.state.refinement_service = RefinementService(
            settings, httpx.MockTransport(self._service)
        )
        app.dependency_overrides[deps.get_current_user] = lambda: who
        app.dependency_overrides[deps.get_session] = lambda: self.store
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(method, path, json=body, headers=headers)


@pytest.fixture
def boards(monkeypatch: pytest.MonkeyPatch) -> Boards:
    """An answering service behind the EDD router."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    return Boards()


async def test_a_preview_claim_may_not_act(boards: Boards) -> None:
    """Break: a preview signed as allowed to act, or a page told of a preview."""
    boards.answer = lambda _request: httpx.Response(200, json=DOCUMENT)
    answer = await boards.ask("POST", BRIEF, {"stage": "design_and_build"})

    (call,) = boards.calls
    claim = _claim(call)
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/edd/boards/{BOARD}/brief",
    )
    assert json.loads(call.content) == {"stage": "design_and_build"}
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        False,
        [],
    )
    assert (answer.status_code, answer.json()) == (200, DOCUMENT)
    assert boards.store.log == ["call"]


def _ok(request: httpx.Request) -> httpx.Response:
    """The service's board document, naming a change on a stored write."""
    headers = {"X-Refinement-Changed": "evals"} if request.method != "GET" else {}
    return httpx.Response(200, json=DOCUMENT, headers=headers)


@pytest.mark.parametrize(
    ("method", "path", "body", "upstream", "may_act", "notified"),
    [
        ("GET", "/refinement/edd/templates", None, "/v1/edd/templates", False, False),
        ("GET", "/refinement/edd/boards", None, "/v1/edd/boards", False, False),
        ("POST", "/refinement/edd/boards", {"name": "N"}, "/v1/edd/boards", True, True),
        ("GET", ONE, None, f"/v1/edd/boards/{BOARD}", False, False),
        ("PUT", ONE, {"name": "N"}, f"/v1/edd/boards/{BOARD}", True, True),
        ("DELETE", ONE, None, f"/v1/edd/boards/{BOARD}", True, True),
        (
            "POST",
            f"{ONE}/iterations",
            {"summary": "ran"},
            f"/v1/edd/boards/{BOARD}/iterations",
            True,
            True,
        ),
        (
            "POST",
            f"{ONE}/validate",
            {},
            f"/v1/edd/boards/{BOARD}/validate",
            False,
            False,
        ),
        (
            "POST",
            f"{ONE}/scaffold-preview",
            {},
            f"/v1/edd/boards/{BOARD}/scaffold-preview",
            False,
            False,
        ),
    ],
)
async def test_each_route_forwards_with_its_own_claim(
    boards: Boards,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    upstream: str,
    may_act: bool,
    notified: bool,
) -> None:
    """Break: a route sent as another method, allowed to act when it only reads,
    or a page told of a preview."""
    boards.answer = _ok
    answer = await boards.ask(method, path, body)
    (call,) = boards.calls
    assert (answer.status_code, call.method, str(call.url)) == (
        200,
        method,
        SERVICE_URL + upstream,
    )
    assert _claim(call)["may_act"] is may_act
    assert ("notify" in " ".join(boards.store.log)) is notified


async def test_a_bad_board_id_never_reaches_the_service(boards: Boards) -> None:
    """Break: a board id with a slash or a dot forwarded upstream."""
    answer = await boards.ask("GET", "/refinement/edd/boards/../admin")
    assert (answer.status_code, boards.calls) == (404, [])


async def test_an_upstream_miss_is_a_missing_board(boards: Boards) -> None:
    """Break: the service's not_found turned into the app being down."""
    boards.answer = lambda _request: httpx.Response(404, json={"error": "not_found"})
    answer = await boards.ask("PUT", ONE, {"name": "N"})
    assert answer.status_code == 404
    assert "Board not found" in answer.text


async def test_a_missing_address_is_the_service_being_down(boards: Boards) -> None:
    """Break: an older service without the route reported as a missing board."""
    boards.answer = lambda _request: httpx.Response(404, json={"error": "unknown"})
    answer = await boards.ask("GET", ONE)
    assert answer.status_code == 503


async def test_a_switched_off_service_is_an_unknown_route(boards: Boards) -> None:
    """Break: the routes answering while refinement has no address."""
    boards.settings["refinement_service_url"] = ""
    answer = await boards.ask("GET", "/refinement/edd/boards")
    assert (answer.status_code, boards.calls) == (404, [])


async def test_a_key_cannot_change_a_board(boards: Boards) -> None:
    """Break: an API key accepted for a stored change."""
    boards.services.settings.identity.api_key_prefix = "se_"
    answer = await boards.ask(
        "POST",
        "/refinement/edd/boards",
        {"name": "N"},
        headers={"Authorization": "Bearer se_live"},
    )
    assert (answer.status_code, boards.calls) == (403, [])


async def test_nobody_signed_in_is_refused(boards: Boards) -> None:
    """Break: a board list given to a caller the app does not know."""

    def nobody() -> Principal:
        """The app's answer when no session is present."""
        from fastapi import HTTPException

        raise HTTPException(401)

    boards_app_user = nobody
    settings = ApiSettings(**boards.settings)
    app = FastAPI()
    app.include_router(refinement_edd.router)
    app.state.api_settings = settings
    app.dependency_overrides[deps.get_current_user] = boards_app_user
    app.dependency_overrides[deps.get_session] = lambda: boards.store
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        answer = await client.get("/refinement/edd/boards")
    assert answer.status_code == 401


async def test_a_sharee_is_signed_as_themselves(boards: Boards) -> None:
    """Break: a claim that grants action, or names the workflow's owner."""
    boards.answer = _ok
    await boards.ask("GET", "/refinement/edd/boards", who=SHAREE)
    claim = _claim(boards.calls[0])
    assert (claim["sub"], claim["owner"], claim["may_act"]) == (
        SHAREE.user_id,
        SHAREE.user_id,
        False,
    )


def test_the_document_lists_the_edd_routes() -> None:
    """Break: a route mounted in the app and missing from the committed document."""
    import json
    from pathlib import Path

    from ge_api.main import create_app

    document = create_app().openapi()
    paths = {
        method.upper() + " " + path
        for path, item in document["paths"].items()
        if path.startswith("/refinement/edd")
        for method in item
        if method in ("get", "post", "put", "delete")
    }
    expected = {
        "GET /refinement/edd/templates",
        "GET /refinement/edd/boards",
        "POST /refinement/edd/boards",
        "GET /refinement/edd/boards/{board_id}",
        "PUT /refinement/edd/boards/{board_id}",
        "DELETE /refinement/edd/boards/{board_id}",
        "POST /refinement/edd/boards/{board_id}/iterations",
        "POST /refinement/edd/boards/{board_id}/brief",
        "POST /refinement/edd/boards/{board_id}/validate",
        "POST /refinement/edd/boards/{board_id}/scaffold-preview",
    }
    assert paths == expected
    committed = json.loads(
        Path("services/api/openapi.json").read_text(encoding="utf-8")
    )
    assert {
        method.upper() + " " + path
        for path, item in committed["paths"].items()
        if path.startswith("/refinement/edd")
        for method in item
        if method in ("get", "post", "put", "delete")
    } == expected
