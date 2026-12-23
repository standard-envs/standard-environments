"""Who may press a refinement button, what reaches the service and who hears it."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy.dialects import postgresql
from test_refinement_routes import (
    ADMIN,
    OWNER,
    SERVICE_URL,
    SHAREE,
    STRANGER,
    UNAVAILABLE,
    WORKFLOW,
    Store,
    World,
    _claim,
    _Google,
)

from ge_api import deps
from ge_api.routers import refinement
from ge_api.services import refinement_service
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

ONE = f"/refinement/workflows/{WORKFLOW}"
ABOUT = f"refinement:{WORKFLOW}"
SWITCH = (f"{ONE}/switch", {"lane": "mac", "on": False})
GROUP = (f"{ONE}/settings/group", {"lane": "mac", "value": "off"})
PRESSES = {"switch": SWITCH, "setting": GROUP}
NOT_ACCEPTED = "Refinement could not do this. Reload the page and try again."


class Rows(Store):
    """The stored rows, which also answer an owner check and hear a notice."""

    async def scalar(self, statement: Any) -> Any:
        """The one row read, or None."""
        self.log.append("read")
        found = (await self._selected(statement))[:1]
        return found[0][0] if found else None

    async def _selected(self, statement: Any) -> list[tuple[Any, ...]]:
        """The rows *statement* selects."""
        answer = await super().execute(statement)
        self.log.pop()
        return answer

    async def execute(self, statement: Any) -> Any:
        """A notice is noted with the subjects it names; anything else is read."""
        compiled = statement.compile(dialect=postgresql.dialect())
        if "pg_notify" not in str(compiled):
            return await super().execute(statement)
        (subjects,) = [v for v in compiled.params.values() if isinstance(v, list)]
        self.log.append(f"notify {' '.join(subjects)}")
        return None


def _document(request: httpx.Request) -> httpx.Response:
    """The service's answer to a press: a document, and what the press changed."""
    changed = f"{WORKFLOW}, run-1, run-2"
    return httpx.Response(
        200, json={"format": 1, "lanes": []}, headers={"X-Refinement-Changed": changed}
    )


class Presses(World):
    """The app with the owner's rows, and a service that answers a press."""

    def __init__(self) -> None:
        """A deployed service that takes what it is sent."""
        super().__init__()
        self.store = Rows()
        self.answer = _document

    async def press(
        self, who: Principal, path: str, body: Any, **headers: str
    ) -> httpx.Response:
        """What one person's browser gets for pressing the button at *path*."""
        settings = ApiSettings(_env_file=None, **self.settings)
        app = FastAPI()
        app.include_router(refinement.router)
        app.state.api_settings = settings
        app.state.refinement_service = RefinementService(
            settings, httpx.MockTransport(self._service)
        )
        app.dependency_overrides[deps.get_current_user] = lambda: who
        app.dependency_overrides[deps.get_session] = lambda: self.store
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(path, json=body, headers=headers)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Presses:
    """An app, a service and Google, all answering."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    made = Presses()
    # `require_session` reads the services off the request, not through a dependency.
    monkeypatch.setattr(
        deps,
        "get_services",
        lambda _request: SimpleNamespace(
            settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="se_"))
        ),
    )
    return made


async def test_the_owners_press_reaches_the_service_and_tells_the_open_pages(
    world: Presses,
) -> None:
    """Break: a claim that may not act, a lane sent other than written, the service's
    answer dropped, or a page left showing what the press changed."""
    lane = "mac & linux/é"
    answer = await world.press(OWNER, f"{ONE}/switch", {"lane": lane, "on": False})

    (call,) = world.calls
    claim = _claim(call)
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/switch",
    )
    assert json.loads(call.content) == {"lane": lane, "on": False}
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [str(WORKFLOW)],
    )
    assert (answer.status_code, answer.json()) == (200, {"format": 1, "lanes": []})
    # The connection goes back before the call, and the notice is committed after it.
    assert world.store.log == [
        "read",
        "commit",
        "call",
        f"notify {ABOUT} {ABOUT}:run-1 {ABOUT}:run-2",
        "commit",
    ]


async def test_a_setting_goes_to_its_own_address_as_sent(world: Presses) -> None:
    """Break: a setting sent to another name, or a lane added to the workflow's own."""
    await world.press(OWNER, f"{ONE}/settings/hide_off", {"value": "on"})
    (call,) = world.calls
    assert str(call.url) == f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/settings/hide_off"
    assert json.loads(call.content) == {"value": "on"}


@pytest.mark.parametrize("press", PRESSES.values(), ids=PRESSES)
@pytest.mark.parametrize(
    "viewer", [SHAREE, STRANGER, ADMIN], ids=["sharee", "stranger", "admin"]
)
async def test_only_the_owner_may_press(
    world: Presses, viewer: Principal, press: tuple[str, Any]
) -> None:
    """Break: the owner check dropped for the read rule, so a sharee changes things."""
    answer = await world.press(viewer, *press)
    assert (answer.status_code, world.calls) == (404, [])


@pytest.mark.parametrize("press", PRESSES.values(), ids=PRESSES)
async def test_an_api_key_of_the_owner_presses_nothing(
    world: Presses, press: tuple[str, Any]
) -> None:
    """Break: a workflow's key, saved on a developer's machine, pressing buttons."""
    answer = await world.press(OWNER, *press, Authorization="Bearer se_workflow.key")
    assert (answer.status_code, world.calls, world.store.log) == (403, [], [])


async def test_every_button_refuses_an_api_key(world: Presses) -> None:
    """Break: a later button's route added without the helper that refuses a key. A
    button is a POST; a credential choice is a PUT the app keeps itself (ADR-0092)."""
    buttons = [
        route.path
        for route in refinement.router.routes
        if isinstance(route, APIRoute) and "POST" in route.methods
    ]
    assert buttons
    for path in buttons:
        at = re.sub(r"\{[^}]+\}", str(WORKFLOW), path)
        answer = await world.press(OWNER, at, {}, Authorization="Bearer se_a.key")
        assert (path, answer.status_code) == (path, 403)


@pytest.mark.parametrize("value", [True, 1.5, 1.0])
async def test_a_value_of_another_kind_is_not_sent_on_as_a_number(
    world: Presses, value: object
) -> None:
    """Break: a yes or a fraction turned into a number the owner never typed."""
    answer = await world.press(OWNER, f"{ONE}/settings/a_number", {"value": value})
    assert answer.status_code == 422
    assert world.calls == []


async def test_a_whole_number_is_sent_as_one(world: Presses) -> None:
    """Break: the narrowed value refusing a number, or sending it as text."""
    await world.press(OWNER, f"{ONE}/settings/a_number", {"value": 3})

    (call,) = world.calls
    assert json.loads(call.content) == {"value": 3}


@pytest.mark.parametrize("name", ["..%2Fmaster", "Group", "group%3Fx"])
async def test_a_name_that_is_no_setting_builds_no_address(
    world: Presses, name: str
) -> None:
    """Break: the browser's text put into the service's address."""
    answer = await world.press(OWNER, f"{ONE}/settings/{name}", {"value": "on"})
    assert answer.status_code in (404, 422)
    assert world.calls == []


@pytest.mark.parametrize("status", [409, 422])
async def test_a_refusal_carries_the_services_sentence(
    world: Presses, status: int
) -> None:
    """Break: a refusal shown as an outage, so the reason is lost."""
    said = "automatic refinement isn't available yet"
    world.answer = lambda _r: httpx.Response(
        status, json={"error": "not_available_yet", "summary": said}
    )
    answer = await world.press(OWNER, *SWITCH)
    assert (answer.status_code, answer.json()) == (status, {"detail": said})
    assert world.store.log == ["read", "commit", "call"]


@pytest.mark.parametrize("action", ["switch", "settings/{name}"])
def test_a_press_does_not_document_every_422_as_a_list(action: str) -> None:
    """Break: a client generated to read a list, where a refusal sends a sentence."""
    app = FastAPI()
    app.include_router(refinement.router)
    path = f"/refinement/workflows/{{workflow_id}}/{action}"
    answers = app.openapi()["paths"][path]["post"]["responses"]
    assert "content" not in answers["422"]


@pytest.mark.parametrize(
    "summary",
    [
        "the value in /home/someone/repo was refused",
        "no file at ~/notes/plan.md",
        r"could not read C:\Users\someone\plan.md",
        'Traceback (most recent call last): File "x.py", line 3',
        "first line\nsecond line",
        "",
        None,
        7,
    ],
    ids=[
        "path",
        "home",
        "windows",
        "traceback",
        "two lines",
        "empty",
        "none",
        "number",
    ],
)
async def test_a_refusal_shows_nothing_but_a_sentence(
    world: Presses, summary: Any
) -> None:
    """Break: a path or a stack trace of the service's machine shown on the page."""
    body = {"error": "not_accepted", "summary": summary}
    world.answer = lambda _r: httpx.Response(422, json=body)
    answer = await world.press(OWNER, *SWITCH)
    assert (answer.status_code, answer.json()) == (422, {"detail": NOT_ACCEPTED})


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    """A service that isn't there."""
    raise httpx.ConnectError(f"no route to {request.url}")


@pytest.mark.parametrize(
    ("answer", "told"),
    [
        (_refuse_connection, True),
        (lambda _r: httpx.Response(503, json={"error": "unavailable"}), True),
        (lambda _r: httpx.Response(500, text="boom"), True),
        (lambda _r: httpx.Response(404, json={"error": "not_found"}), False),
        (lambda _r: httpx.Response(403, json={"error": "owner_only"}), False),
    ],
    ids=["no connection", "no database", "a fault", "not found", "owner only"],
)
async def test_a_press_without_an_answer_tells_the_pages_to_read_again(
    world: Presses, answer: Any, told: bool
) -> None:
    """Break: a press that may have been done leaves open pages on the old state."""
    world.answer = answer
    got = await world.press(OWNER, *SWITCH)
    assert (got.status_code, got.json()) == (503, {"detail": UNAVAILABLE})
    notice = [f"notify {ABOUT}", "commit"] if told else []
    assert world.store.log == ["read", "commit", "call", *notice]


async def test_without_an_address_there_is_no_button(world: Presses) -> None:
    """Break: the check left off a write route."""
    world.settings["refinement_service_url"] = ""
    for press in PRESSES.values():
        answer = await world.press(OWNER, *press)
        assert (answer.status_code, answer.json()) == (404, {"detail": "Not Found"})
    assert world.store.log == []
