"""Who may press a refinement button, what reaches the service and who hears it."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy.dialects import postgresql
from test_refinement_routes import (
    ADMIN,
    ADMINS_WORKFLOW,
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
from ge_api.db.tables import DataRemoval, TraceRun
from ge_api.routers import refinement
from ge_api.services import refinement_service
from ge_api.services.data_removals import LANE_DELETING
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal

ONE = f"/refinement/workflows/{WORKFLOW}"
ABOUT = f"refinement:{WORKFLOW}"
MODEL_SUBJECT = f"refinement_models:{OWNER.user_id}"
CARD_NOTICES = " ".join(
    f"__live_refinement_cards__:{json.dumps([viewer, str(WORKFLOW)])}"
    for viewer in sorted((OWNER.user_id, SHAREE.user_id))
)
MODEL_NOTICE = (
    f"notify __live_refinement_models__:{json.dumps([ABOUT, MODEL_SUBJECT])} "
    f"{CARD_NOTICES}"
)
SWITCH = (f"{ONE}/switch", {"lane": "mac", "on": False})
GROUP = (f"{ONE}/settings/group", {"lane": "mac", "value": "off"})
MODELS = (f"{ONE}/models", {"cli": "codex", "model": "team-model"})
NIGHTLY = {"lane": "mac", "run": "f-nightly"}
REFINE = (f"{ONE}/refine", {**NIGHTLY, "seen": None})
MARK = (f"{ONE}/mark", {**NIGHTLY, "refined": True})
ROUND = "run-0123456789abcdef"
RETRY = (f"{ONE}/rounds/{ROUND}/build/retry", None)
PULL_RETRY = (f"{ONE}/rounds/{ROUND}/pull-request/retry", None)
COMMENT = (f"{ONE}/rounds/{ROUND}/comments", {"item": "Skills", "text": "Why?"})
REVISE = (f"{ONE}/rounds/{ROUND}/revise", None)
EDIT = (f"{ONE}/rounds/{ROUND}/plan", {"plan": "# Plan", "version": 2})
APPROVE = (f"{ONE}/rounds/{ROUND}/approve", {"version": 2})
SEND = (f"{ONE}/rounds/{ROUND}/send", {})
MASTER = (f"{ONE}/master", {"n": 3})
REPLAN = (f"{ONE}/replan", {"n": 3, "rounds": [ROUND, "run-fedcba9876543210"]})
PRESSES = {
    "switch": SWITCH,
    "setting": GROUP,
    "models": MODELS,
    "refine": REFINE,
    "mark": MARK,
    "retry": RETRY,
    "pull_retry": PULL_RETRY,
    "comment": COMMENT,
    "revise": REVISE,
    "edit": EDIT,
    "approve": APPROVE,
    "send": SEND,
    "master": MASTER,
    "replan": REPLAN,
}
RUN = UUID(int=7)
STARTED = datetime(2026, 12, 22, 10, tzinfo=UTC)
ENDED = datetime(2026, 12, 22, 11, tzinfo=UTC)
#: The handoff finds no staged setting, and gives its connection back.
NOTHING_STAGED = ["read", "commit"]
NOT_ACCEPTED = "Refinement could not do this. Reload the page and try again."


class Selected(list[Any]):
    """Selected rows, read either by walking them or as a session's result."""

    def one_or_none(self) -> Any:
        """The one row, or None."""
        return self[0] if self else None

    def all(self) -> list[Any]:
        """Every row."""
        return self


class Rows(Store):
    """The stored rows, which also answer an owner check and hear a notice."""

    async def scalar(self, statement: Any) -> Any:
        """The one row read, or None."""
        self.log.append("read")
        found = (await self._selected(statement))[:1]
        return found[0][0] if found else None

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of each selected row."""
        return [row[0] for row in await self.execute(statement)]

    async def _selected(self, statement: Any) -> list[tuple[Any, ...]]:
        """The rows *statement* selects."""
        answer = await super().execute(statement)
        self.log.pop()
        return answer

    async def execute(self, statement: Any) -> Any:
        """A notice is noted with the subjects it names; anything else is read."""
        compiled = statement.compile(dialect=postgresql.dialect())
        if "pg_notify" not in str(compiled):
            return Selected(await super().execute(statement))
        (payload,) = [v for v in compiled.params.values() if v != "ge_live_changes"]
        notice = " ".join(payload) if isinstance(payload, list) else payload
        self.log.append(f"notify {notice}")
        return None


def _document(request: httpx.Request) -> httpx.Response:
    """The service's answer to a press: a document, and what the press changed."""
    changed = (
        str(WORKFLOW)
        if request.url.path.endswith("/models")
        else f"{WORKFLOW}, run-1, run-2"
    )
    return httpx.Response(
        200, json={"format": 1, "lanes": []}, headers={"X-Refinement-Changed": changed}
    )


def _run(
    number: int, folder: str, workflow: UUID = WORKFLOW, ended: datetime | None = ENDED
) -> TraceRun:
    """One stored run, whose name on the page is not its folder."""
    return TraceRun(
        run_id=UUID(int=number),
        workflow_id=workflow,
        lane="mac",
        name=folder.removeprefix("f-"),
        folder=folder,
        started_at=STARTED,
        last_event_at=ENDED,
        ended_at=ended,
    )


class Presses(World):
    """The app with the owner's rows, and a service that answers a press."""

    def __init__(self) -> None:
        """A deployed service that takes what it is sent."""
        super().__init__()
        self.services = SimpleNamespace(
            settings=SimpleNamespace(
                identity=SimpleNamespace(api_key_prefix="se_"),
                cheaperinference_byok_enabled=True,
            ),
            runner=None,
            runners={},
            gateway_route_lifecycle=object(),
        )
        self.store = Rows()
        self.store.rows += [
            _run(RUN.int, "f-nightly"),
            _run(8, "f-live", ended=None),
            _run(9, "f-theirs", workflow=ADMINS_WORKFLOW),
        ]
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
        app.state.services = self.services
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(path, json=body, headers=headers)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Presses:
    """An app, a service and Google, all answering."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    return Presses()


async def test_the_owners_press_reaches_the_service_and_tells_the_open_pages(
    world: Presses,
) -> None:
    """Break: a claim that may not act, a lane sent other than written, the service's
    answer dropped, or a page left showing what the press changed."""
    lane = "mac & linux é"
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
        "read",
        "commit",
        *NOTHING_STAGED,
        "call",
        "read",
        f"notify {ABOUT} {ABOUT}:run-1 {ABOUT}:run-2 {CARD_NOTICES}",
        "commit",
    ]


@pytest.mark.parametrize("scope", [{}, {"lane": None}], ids=["omitted", "null"])
async def test_a_setting_goes_to_its_own_address_as_sent(
    world: Presses, scope: dict[str, None]
) -> None:
    """Break: a setting sent to another name or the workflow scope rewritten."""
    body = {"value": "on", **scope}
    answer = await world.press(OWNER, f"{ONE}/settings/hide_off", body)
    assert answer.status_code == 200
    (call,) = world.calls
    assert str(call.url) == f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/settings/hide_off"
    assert json.loads(call.content) == body


@pytest.mark.parametrize("press", [SWITCH, GROUP], ids=["switch", "save"])
@pytest.mark.parametrize("lane", ["control plane", "control%20plane"])
async def test_lane_writes_trim_padding(
    world: Presses, press: tuple[str, dict[str, Any]], lane: str
) -> None:
    """Write to the lane that ingest stored, preserving internal spaces and percent."""
    path, body = press
    answer = await world.press(OWNER, path, {**body, "lane": f"  {lane}  "})
    assert answer.status_code == 200
    (call,) = world.calls
    assert json.loads(call.content) == {**body, "lane": lane}


@pytest.mark.parametrize("press", [SWITCH, GROUP], ids=["switch", "save"])
@pytest.mark.parametrize(
    "lane",
    ["", " \t ", ".", "..", "a/b", r"a\b", "a\nb", "é" * 128],
    ids=[
        "empty",
        "whitespace",
        "dot",
        "dot-dot",
        "slash",
        "backslash",
        "control",
        "bytes",
    ],
)
async def test_invalid_lane_writes_are_not_forwarded(
    world: Presses, press: tuple[str, dict[str, Any]], lane: str
) -> None:
    """Reject invalid lane names before an owner's press can reach the service."""
    path, body = press
    answer = await world.press(OWNER, path, {**body, "lane": lane})
    assert (answer.status_code, world.calls, world.store.log) == (422, [], [])


@pytest.mark.parametrize("scope", [{}, {"lane": None}], ids=["omitted", "null"])
async def test_a_switch_requires_a_named_lane(
    world: Presses, scope: dict[str, None]
) -> None:
    """A switch needs an explicit lane even though saves can use workflow scope."""
    answer = await world.press(OWNER, f"{ONE}/switch", {"on": False, **scope})
    assert (answer.status_code, world.calls, world.store.log) == (422, [], [])


async def test_owner_adds_a_model_with_service_defaults(world: Presses) -> None:
    """Break: no owner press, changed wire defaults, or no workflow notice."""
    document = {
        "format": 1,
        "settings": [],
        "setting_texts": [],
        "setting_defaults": [],
    }
    world.answer = lambda _request: httpx.Response(
        200, json=document, headers={"X-Refinement-Changed": str(WORKFLOW)}
    )
    answer = await world.press(OWNER, *MODELS)
    assert (answer.status_code, answer.json()) == (200, document)

    (call,) = world.calls
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/models",
    )
    assert json.loads(call.content) == {
        "cli": "codex",
        "model": "team-model",
        "efforts": [],
        "remove": False,
    }
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [str(WORKFLOW)],
    )
    assert world.store.log == [
        "read",
        "commit",
        *NOTHING_STAGED,
        "call",
        "read",
        MODEL_NOTICE,
        "commit",
    ]


@pytest.mark.parametrize(
    ("options", "efforts", "remove"),
    [
        ({"efforts": ["high", "xhigh"]}, ["high", "xhigh"], False),
        ({"remove": True}, [], True),
    ],
    ids=["add with efforts", "remove"],
)
async def test_model_options_reach_the_service(
    world: Presses, options: dict[str, Any], efforts: list[str], remove: bool
) -> None:
    """Break: explicit efforts or a removal replaced with defaults."""
    path, model = MODELS
    answer = await world.press(OWNER, path, {**model, **options})
    assert answer.status_code == 200
    (call,) = world.calls
    assert json.loads(call.content) == {
        "cli": "codex",
        "model": "team-model",
        "efforts": efforts,
        "remove": remove,
    }
    assert world.store.log[-2:] == [MODEL_NOTICE, "commit"]


@pytest.mark.parametrize(
    "wrong",
    [{"cli": 7}, {"model": "a\0b"}, {"efforts": [7]}, {"remove": 1}, {"lane": "mac"}],
    ids=["cli type", "model NUL", "effort type", "remove type", "extra lane"],
)
async def test_model_shape_is_checked_before_forwarding(
    world: Presses, wrong: dict[str, Any]
) -> None:
    """Break: a malformed body coerced or forwarded as an owner press."""
    path, model = MODELS
    answer = await world.press(OWNER, path, {**model, **wrong})
    assert (answer.status_code, world.calls, world.store.log) == (422, [], [])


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
    """Forward a numeric value under a setting name that contains a digit."""
    answer = await world.press(OWNER, f"{ONE}/settings/a_number2", {"value": 3})
    assert answer.status_code == 200

    (call,) = world.calls
    assert call.url.path == f"/v1/workflows/{WORKFLOW}/settings/a_number2"
    assert json.loads(call.content) == {"value": 3}


@pytest.mark.parametrize("name", ["..%2Fmaster", "Group", "group%3Fx"])
async def test_a_name_that_is_no_setting_builds_no_address(
    world: Presses, name: str
) -> None:
    """Break: the browser's text put into the service's address."""
    answer = await world.press(OWNER, f"{ONE}/settings/{name}", {"value": "on"})
    assert answer.status_code in (404, 422)
    assert world.calls == []


@pytest.mark.parametrize("press", [SWITCH, MODELS], ids=["switch", "models"])
@pytest.mark.parametrize("status", [409, 422])
async def test_a_refusal_carries_the_services_sentence(
    world: Presses, press: tuple[str, Any], status: int
) -> None:
    """Break: a refusal shown as an outage, so the reason is lost."""
    said = "automatic refinement isn't available yet"
    world.answer = lambda _r: httpx.Response(
        status,
        json={
            "error": "not_available_yet",
            "summary": said,
            "diagnostic": "local only",
        },
    )
    answer = await world.press(OWNER, *press)
    assert (answer.status_code, answer.json()) == (status, {"detail": said})
    reads = ["read", "read"] if press == SWITCH else ["read"]
    assert world.store.log == [*reads, "commit", *NOTHING_STAGED, "call"]


@pytest.mark.parametrize(
    "action",
    [
        "switch",
        "settings/{name}",
        "models",
        "refine",
        "mark",
        "rounds/{round_id}/build/retry",
        "rounds/{round_id}/pull-request/retry",
        "rounds/{round_id}/comments",
        "master",
        "replan",
    ],
)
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
@pytest.mark.parametrize("press", [SWITCH, MODELS], ids=["switch", "models"])
async def test_a_press_without_an_answer_tells_the_pages_to_read_again(
    world: Presses, answer: Any, told: bool, press: tuple[str, Any]
) -> None:
    """Break: a press that may have been done leaves open pages on the old state."""
    world.answer = answer
    got = await world.press(OWNER, *press)
    assert (got.status_code, got.json()) == (503, {"detail": UNAVAILABLE})
    subject = MODEL_NOTICE if press == MODELS else f"notify {ABOUT} {CARD_NOTICES}"
    notice = ["read", subject, "commit"] if told else []
    reads = ["read", "read"] if press == SWITCH else ["read"]
    assert world.store.log == [*reads, "commit", *NOTHING_STAGED, "call", *notice]


async def test_a_press_no_claim_is_made_for_says_nothing_was_sent(
    world: Presses,
) -> None:
    """Break: a press that never left the app, said to be perhaps under way."""
    world.settings["refinement_claim_private_key"] = "not a key"
    got = await world.press(OWNER, *SWITCH)
    said = "Refinement is unavailable, so nothing was sent. Try again later."
    assert (got.status_code, got.json()) == (503, {"detail": said})
    assert "call" not in world.store.log


async def test_without_an_address_there_is_no_button(world: Presses) -> None:
    """Break: the check left off a write route."""
    world.settings["refinement_service_url"] = ""
    for press in PRESSES.values():
        answer = await world.press(OWNER, *press)
        assert (answer.status_code, answer.json()) == (404, {"detail": "Not Found"})
    assert world.store.log == []


@pytest.mark.parametrize("seen", [None, ROUND], ids=["no round", "a round"])
async def test_a_refine_carries_the_runs_facts_from_the_apps_own_row(
    world: Presses, seen: str | None
) -> None:
    """Break: the run's id or times left out or taken from the browser, the run found
    by its name, or the round the page showed dropped."""
    answer = await world.press(OWNER, f"{ONE}/refine", {**NIGHTLY, "seen": seen})

    assert answer.status_code == 200
    (call,) = world.calls
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/refine",
    )
    assert json.loads(call.content) == {
        **NIGHTLY,
        "seen": seen,
        "run_id": str(RUN),
        "started_at": "2026-12-22T10:00:00+00:00",
        "ended_at": "2026-12-22T11:00:00+00:00",
    }
    # The row is read while the folder is still held, and the connection goes back.
    assert world.store.log[:7] == [
        "read",
        "read",
        "read",
        "commit",
        *NOTHING_STAGED,
        "call",
    ]


async def test_a_run_still_going_is_sent_with_no_end(world: Presses) -> None:
    """Break: an end made up, or a run refused here by a rule that is the service's."""
    sent = {"lane": "mac", "run": "f-live", "seen": None}
    await world.press(OWNER, f"{ONE}/refine", sent)
    (call,) = world.calls
    assert json.loads(call.content)["ended_at"] is None


@pytest.mark.parametrize(
    ("seen", "agent"),
    [
        (None, {"cli": "claude", "model": "claude-opus-5-5", "effort": "high"}),
        (ROUND, {"cli": "claude", "model": "", "effort": "high"}),
        (None, {"cli": "agy", "model": "gemini-4-neon", "effort": ""}),
        (ROUND, {"cli": "agy", "model": "", "effort": ""}),
        (None, None),
    ],
    ids=["full", "default model", "default effort", "both empty", "explicit null"],
)
async def test_a_refine_forwards_an_optional_agent_override(
    world: Presses, seen: str | None, agent: dict[str, str] | None
) -> None:
    """Break: `agent` dropped, defaulted, or overwriting `seen` or run facts."""
    body = {**NIGHTLY, "seen": seen, "agent": agent}
    answer = await world.press(OWNER, f"{ONE}/refine", body)

    assert answer.status_code == 200
    (call,) = world.calls
    assert json.loads(call.content) == {
        **NIGHTLY,
        "seen": seen,
        "agent": agent,
        "run_id": str(RUN),
        "started_at": "2026-12-22T10:00:00+00:00",
        "ended_at": "2026-12-22T11:00:00+00:00",
    }


async def test_a_refine_forwards_an_empty_cli_and_maps_the_services_refusal(
    world: Presses,
) -> None:
    """Break: empty `cli` refused locally instead of using the service's own wording."""
    said = "a round runs on claude, codex, agy"
    world.answer = lambda request: httpx.Response(
        422, json={"error": "bad_value", "summary": said}
    )
    agent = {"cli": "", "model": "", "effort": ""}
    answer = await world.press(
        OWNER, f"{ONE}/refine", {**NIGHTLY, "seen": None, "agent": agent}
    )

    assert (answer.status_code, answer.json()) == (422, {"detail": said})
    (call,) = world.calls
    assert json.loads(call.content)["agent"] == agent
    assert world.store.log == [
        "read",
        "read",
        "read",
        "commit",
        *NOTHING_STAGED,
        "call",
    ]


@pytest.mark.parametrize(
    "agent",
    [
        {"model": "", "effort": ""},
        {"cli": "claude", "effort": ""},
        {"cli": "claude", "model": ""},
        {"cli": "claude", "model": "", "effort": "", "extra": "x"},
        {"cli": 1, "model": "", "effort": ""},
        {"cli": "claude", "model": True, "effort": ""},
        {"cli": "claude", "model": "", "effort": None},
        {"cli": "cl\x00aude", "model": "", "effort": ""},
        {"cli": "claude", "model": "m\x00", "effort": ""},
        {"cli": "claude", "model": "", "effort": "e\x00"},
        "claude",
        {},
    ],
    ids=[
        "no cli",
        "no model",
        "no effort",
        "extra key",
        "int cli",
        "bool model",
        "null effort",
        "nul cli",
        "nul model",
        "nul effort",
        "not object",
        "empty object",
    ],
)
async def test_a_malformed_refine_agent_is_not_sent_on(
    world: Presses, agent: Any
) -> None:
    """Break: a partial, extra-key, non-string or NUL agent reaching the service."""
    body = {**NIGHTLY, "seen": None, "agent": agent}
    answer = await world.press(OWNER, f"{ONE}/refine", body)
    assert (answer.status_code, world.calls) == (422, [])


@pytest.mark.parametrize(
    ("viewer", "headers", "expected"),
    [
        (SHAREE, {}, 404),
        (STRANGER, {}, 404),
        (ADMIN, {}, 404),
        (OWNER, {"Authorization": "Bearer se_workflow.key"}, 403),
    ],
    ids=["sharee", "stranger", "admin", "api key"],
)
async def test_only_the_owners_session_may_refine_with_an_agent(
    world: Presses, viewer: Principal, headers: dict[str, str], expected: int
) -> None:
    """Break: sending `agent` bypassing owner or browser-session authorization."""
    agent = {"cli": "claude", "model": "claude-opus-5-5", "effort": "high"}
    body = {**NIGHTLY, "seen": None, "agent": agent}
    answer = await world.press(viewer, f"{ONE}/refine", body, **headers)
    assert (answer.status_code, world.calls) == (expected, [])


def test_refine_openapi_documents_optional_agent_override() -> None:
    """Break: OpenAPI contract requiring `agent` or dropping `RefineAgent` bounds."""
    app = FastAPI()
    app.include_router(refinement.router)
    schemas = app.openapi()["components"]["schemas"]
    refine = schemas["Refine"]
    agent = schemas["RefineAgent"]
    assert "agent" in refine["properties"]
    assert "agent" not in refine["required"]
    assert "seen" in refine["required"]
    assert refine["properties"]["agent"]["anyOf"] == [
        {"$ref": "#/components/schemas/RefineAgent"},
        {"type": "null"},
    ]
    assert agent["additionalProperties"] is False
    assert agent["required"] == ["cli", "model", "effort"]
    for field in ("cli", "model", "effort"):
        assert agent["properties"][field]["pattern"] == r"^[^\x00]*$"


@pytest.mark.parametrize("folder", ["f-theirs", "nightly"], ids=["another", "a name"])
async def test_a_run_the_workflow_has_not_is_not_found(
    world: Presses, folder: str
) -> None:
    """Break: a run looked up without its workflow, or by its name."""
    sent = {"lane": "mac", "run": folder, "seen": None}
    answer = await world.press(OWNER, f"{ONE}/refine", sent)
    assert (answer.status_code, world.calls) == (404, [])


@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("refine", {**NIGHTLY, "seen": None, "run_id": str(UUID(int=9))}),
        ("refine", {**NIGHTLY, "seen": None, "ended_at": "2026-01-01T00:00:00Z"}),
        ("refine", NIGHTLY),
        ("refine", {"lane": "", "run": "f-nightly", "seen": None}),
        ("refine", {"lane": "mac", "run": "f\x00", "seen": None}),
        ("mark", {**NIGHTLY, "refined": "no"}),
        ("mark", NIGHTLY),
    ],
    ids=["an id", "a time", "no seen", "no lane", "a nul", "a word", "no value"],
)
async def test_a_body_of_another_shape_is_not_sent_on(
    world: Presses, action: str, body: dict[str, Any]
) -> None:
    """Break: the browser's own facts sent on, `seen` left to default, or a yes
    read out of a word."""
    answer = await world.press(OWNER, f"{ONE}/{action}", body)
    assert (answer.status_code, world.calls) == (422, [])


async def test_a_mark_goes_to_its_own_address(world: Presses) -> None:
    """Break: a mark sent elsewhere, or its value turned over."""
    await world.press(OWNER, f"{ONE}/mark", {**NIGHTLY, "refined": False})
    (call,) = world.calls
    assert str(call.url) == f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/mark"
    assert json.loads(call.content) == {**NIGHTLY, "refined": False}


@pytest.mark.parametrize(
    ("press", "action"),
    [(RETRY, "build/retry"), (PULL_RETRY, "pull-request/retry")],
    ids=["build", "pull request"],
)
async def test_a_retry_names_the_round_and_claims_only_its_workflow(
    world: Presses, press: tuple[str, Any], action: str
) -> None:
    """Break: the retry sent under the workflow's address, or a claim for more than
    the workflow the caller was checked to own."""
    await world.press(OWNER, *press)
    (call,) = world.calls
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/rounds/{ROUND}/{action}",
    )
    assert call.content == b""
    claim = _claim(call)
    assert (claim["may_act"], claim["workflows"]) == (True, [str(WORKFLOW)])


@pytest.mark.parametrize("round_id", ["..%2F..%2Fmaster", ".hidden", "Run%3Fx"])
async def test_a_name_that_is_no_round_builds_no_address(
    world: Presses, round_id: str
) -> None:
    """Break: the browser's text put into the service's address."""
    answer = await world.press(OWNER, f"{ONE}/rounds/{round_id}/build/retry", None)
    assert answer.status_code in (404, 422)
    assert world.calls == []


@pytest.mark.parametrize(
    ("press", "waited_for"),
    [
        (REFINE, True),
        (RETRY, True),
        (PULL_RETRY, True),
        ((f"{ONE}/switch", {"lane": "mac", "on": True}), True),
        ((f"{ONE}/settings/group", {"lane": "mac", "value": "on"}), True),
        (SWITCH, False),
        (MARK, False),
        ((f"{ONE}/settings/hide_off", {"value": "on"}), False),
        (REVISE, True),
        (APPROVE, True),
        (SEND, True),
        (EDIT, False),
        (MASTER, True),
        (REPLAN, True),
        ((f"{ONE}/settings/master_start", {"value": "complete"}), True),
    ],
    ids=[
        "refine",
        "retry",
        "pull retry",
        "on",
        "group",
        "off",
        "mark",
        "another setting",
        "revise",
        "approve",
        "send",
        "edit",
        "master",
        "replan",
        "when the master starts",
    ],
)
async def test_only_a_press_that_can_start_work_is_waited_for(
    world: Presses,
    monkeypatch: pytest.MonkeyPatch,
    press: tuple[str, Any],
    waited_for: bool,
) -> None:
    """Break: the call's limit back on a press that starts a machine, which then reads
    as failed while it goes on, or the limit taken off every press."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    async def slow(request: httpx.Request) -> httpx.Response:
        """A service that answers only after the app's limit."""
        await asyncio.sleep(0.2)
        return _document(request)

    world.answer = slow
    answer = await world.press(OWNER, *press)
    assert answer.status_code == (200 if waited_for else 503)


@pytest.mark.parametrize(
    ("press", "action"),
    [(REVISE, "revise"), (EDIT, "plan"), (APPROVE, "approve"), (SEND, "send")],
    ids=["revise", "edit", "approve", "send"],
)
async def test_a_press_on_a_plan_goes_to_its_rounds_own_address_as_sent(
    world: Presses, press: tuple[str, Any], action: str
) -> None:
    """Break: a press sent to another action, a field added or dropped on the way,
    or a claim for more than the workflow the caller was checked to own."""
    answer = await world.press(OWNER, *press)

    (call,) = world.calls
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/rounds/{ROUND}/{action}",
    )
    body = None if press[1] is None else json.loads(call.content)
    assert (body, answer.status_code) == (press[1], 200)
    claim = _claim(call)
    assert (claim["may_act"], claim["workflows"]) == (True, [str(WORKFLOW)])


@pytest.mark.parametrize(
    ("press", "action"), [(MASTER, "master"), (REPLAN, "replan")], ids=["now", "again"]
)
async def test_a_master_is_asked_for_at_the_workflows_own_address_as_sent(
    world: Presses, press: tuple[str, Any], action: str
) -> None:
    """Break: a group number or a ticked round dropped or changed on the way."""
    answer = await world.press(OWNER, *press)

    (call,) = world.calls
    assert str(call.url) == f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/{action}"
    assert (json.loads(call.content), answer.status_code) == (press[1], 200)


@pytest.mark.parametrize(
    "body",
    [{"rounds": [ROUND]}, {"n": "3", "rounds": [ROUND]}, {"n": 3, "rounds": ["../x"]}],
    ids=["no number", "a number as text", "no round's id"],
)
async def test_a_replan_of_another_shape_is_not_sent_on(
    world: Presses, body: dict[str, Any]
) -> None:
    """Break: a press without the group it was made on, or with text that is no id."""
    answer = await world.press(OWNER, f"{ONE}/replan", body)
    assert (answer.status_code, world.calls) == (422, [])


async def test_a_comment_goes_to_its_rounds_own_address_as_typed(
    world: Presses,
) -> None:
    """Break: a comment sent to the workflow's address, its words changed, an emptied
    box not sent so the draft stays, or the round's pages not told."""
    sent = {"item": "A heading, as it reads", "text": ""}
    answer = await world.press(OWNER, f"{ONE}/rounds/{ROUND}/comments", sent)

    (call,) = world.calls
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/rounds/{ROUND}/comments",
    )
    assert json.loads(call.content) == sent
    claim = _claim(call)
    assert (claim["may_act"], claim["workflows"]) == (True, [str(WORKFLOW)])
    assert answer.status_code == 200
    assert (
        f"notify {ABOUT} {ABOUT}:run-1 {ABOUT}:run-2 {CARD_NOTICES}" in world.store.log
    )


@pytest.mark.parametrize(
    ("said", "status", "detail"),
    [("not_found", 404, "Plan not found"), ("unknown_format", 503, UNAVAILABLE)],
)
async def test_a_comment_on_a_round_the_service_does_not_have_is_not_found(
    world: Presses, said: str, status: int, detail: str
) -> None:
    """Break: a round that is gone read as an outage, so the reader waits for it to come
    back; or a service of another format read as a plan that is gone."""
    world.answer = lambda _r: httpx.Response(404, json={"error": said})
    answer = await world.press(OWNER, *COMMENT)
    assert (answer.status_code, answer.json()) == (status, {"detail": detail})


@pytest.mark.parametrize(
    "round_id", ["Shop-1", "..%2Fworkflows", "%2e%2e", "a%3Fb", ".hidden"]
)
async def test_a_comment_on_an_id_no_round_has_is_not_sent(
    world: Presses, round_id: str
) -> None:
    """Break: the browser's text put into the service's address."""
    path = f"{ONE}/rounds/{round_id}/comments"
    answer = await world.press(OWNER, path, COMMENT[1])
    assert (answer.status_code, world.calls) == (404, [])


@pytest.mark.parametrize(
    "body",
    [
        {"item": "Skills"},
        {"text": "Why?"},
        {"item": "Skills", "text": None},
        {"item": "Skills", "text": "Why?", "lane": "mac"},
    ],
    ids=["no text", "no point", "null text", "a field more"],
)
async def test_a_comment_of_another_shape_is_not_sent(
    world: Presses, body: dict[str, Any]
) -> None:
    """Break: a missing text sent on as an empty one, which removes the draft."""
    answer = await world.press(OWNER, f"{ONE}/rounds/{ROUND}/comments", body)
    assert (answer.status_code, world.calls) == (422, [])


@pytest.mark.parametrize("how", ["read", "comment"])
async def test_a_round_names_its_run_as_the_app_does(world: Presses, how: str) -> None:
    """Break: a plan headed by its run's folder, which the service knows it by, or
    by the name of another workflow's or lane's run in a folder spelled alike."""
    rounds = [
        {"lane": "mac", "run": "f-nightly"},
        {"lane": "mac", "run": "f-theirs"},
        {"lane": "linux", "run": "f-nightly"},
        {
            "lane": None,
            "run": None,
            "sources": [
                {"lane": "mac", "run": "f-nightly", "round": "r1"},
                {"lane": None, "run": None, "round": "m1"},
            ],
        },
    ]
    world.answer = lambda _r: httpx.Response(
        200,
        json={"rounds": rounds},
        headers={"X-Refinement-Changed": str(WORKFLOW)},
    )
    if how == "read":
        answer = await world.get(OWNER, f"{ONE}/rounds/{ROUND}")
    else:
        answer = await world.press(OWNER, *COMMENT)
    answered = answer.json()["rounds"]
    named = [each.get("run_name") for each in answered]
    assert (answer.status_code, named) == (200, ["nightly", None, None, None])
    # A master has no run of its own; the plans it drew from are named.
    drew = [each.get("run_name") for each in answered[-1]["sources"]]
    assert drew == ["nightly", None]


async def test_a_masters_sources_are_named_by_one_read(world: Presses) -> None:
    """Break: the run table read once for each plan a master drew from."""
    reads = []
    for folders in (["f-nightly"], ["f-nightly", "f-live", "f-theirs"]):
        sources = [{"lane": "mac", "run": each, "round": each} for each in folders]
        master = {"lane": None, "run": None, "sources": sources}
        world.answer = lambda _r, sent=master: httpx.Response(
            200, json={"rounds": [sent]}
        )
        world.store.log.clear()
        answer = await world.get(OWNER, f"{ONE}/rounds/{ROUND}")
        reads.append(world.store.log.count("read"))

    drew = [each.get("run_name") for each in answer.json()["rounds"][0]["sources"]]
    assert drew == ["nightly", "live", None]
    assert reads[0] == reads[1]


async def test_the_workflow_read_names_rounds_and_sources_in_one_read(
    world: Presses,
) -> None:
    """Break: L2 drops older run names or queries once per round/source."""
    rounds = [
        {"lane": "mac", "run": "f-nightly"},
        {"lane": "mac", "run": "f-nightly"},
        {
            "lane": None,
            "run": None,
            "sources": [
                {"lane": "mac", "run": "f-nightly", "round": "r1"},
                {"lane": "mac", "run": "f-live", "round": "r2"},
                {"lane": "linux", "run": "f-nightly", "round": "r3"},
                {"lane": None, "run": None, "round": "m1"},
            ],
        },
    ]
    world.answer = lambda _r: httpx.Response(200, json={"rounds": rounds})
    world.store.log.clear()
    answer = await world.get(OWNER, ONE)
    answered = answer.json()["rounds"]
    assert answer.status_code == 200
    assert [each.get("run_name") for each in answered] == ["nightly", "nightly", None]
    assert [each["run"] for each in answered] == ["f-nightly", "f-nightly", None]
    assert [each.get("run_name") for each in answered[-1]["sources"]] == [
        "nightly",
        "live",
        None,
        None,
    ]
    assert [each["run"] for each in answered[-1]["sources"]] == [
        "f-nightly",
        "f-live",
        "f-nightly",
        None,
    ]
    assert world.store.log == ["read", "commit", "call", "read", "read"]


@pytest.mark.parametrize(
    "press",
    [SWITCH, GROUP, REFINE, MARK, MASTER, REPLAN],
    ids=["switch", "lane setting", "refine", "mark", "master", "replan"],
)
async def test_lane_presses_return_409_while_lane_removal_is_open(
    world: Presses, press: tuple[str, Any]
) -> None:
    """Open lane removals block lane and Master presses before calling the service."""
    world.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=99),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=ENDED,
            attempts=0,
            created_at=ENDED,
        )
    )
    answer = await world.press(OWNER, *press)
    assert (answer.status_code, answer.json(), world.calls) == (
        409,
        {"detail": LANE_DELETING},
        [],
    )
    # Workflow-level settings and other lanes remain writable.
    workflow_setting = await world.press(
        OWNER, f"{ONE}/settings/hide_off", {"value": "on"}
    )
    other_lane = await world.press(
        OWNER, f"{ONE}/switch", {"lane": "linux", "on": True}
    )
    assert (workflow_setting.status_code, other_lane.status_code) == (200, 200)


@pytest.mark.parametrize(
    "press",
    [RETRY, PULL_RETRY, COMMENT, REVISE, EDIT, APPROVE, SEND],
    ids=["retry", "pull_retry", "comment", "revise", "edit", "approve", "send"],
)
async def test_round_presses_return_409_while_rounds_lane_is_deleting(
    world: Presses, press: tuple[str, Any]
) -> None:
    """Round-scoped writes refuse rounds of (or sourcing) an open lane removal."""
    world.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=100),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=ENDED,
            attempts=0,
            created_at=ENDED,
        )
    )
    round_lane = "mac"

    def reply(request: httpx.Request) -> httpx.Response:
        """Serve the round lookup for the guard, or the action document."""
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "rounds": [
                        {
                            "id": ROUND,
                            "workflow": str(WORKFLOW),
                            "kind": "lane",
                            "lane": round_lane,
                            "sources": [],
                        }
                    ]
                },
            )
        return _document(request)

    world.answer = reply
    blocked = await world.press(OWNER, *press)
    assert (blocked.status_code, blocked.json()) == (409, {"detail": LANE_DELETING})
    assert [call.method for call in world.calls] == ["GET"]

    world.calls.clear()
    round_lane = "linux"
    allowed = await world.press(OWNER, *press)
    assert allowed.status_code == 200
    assert [call.method for call in world.calls] == ["GET", "POST"]
