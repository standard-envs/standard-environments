"""Whose refinement records the app asks for, and what a page is told when it can't."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from selected_reads_support import selected_rows

import ge_api.main as main_module
from ge_api import deps
from ge_api.db.tables import TraceFolder, TraceFolderShare
from ge_api.routers import refinement
from ge_api.services import refinement_service
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_api.testing import test_database_url as database_url
from ge_core.ports.identity import Principal, Role

NOW = datetime(2026, 12, 22, tzinfo=UTC)
WORKFLOW, ADMINS_WORKFLOW, EVENT = UUID(int=1), UUID(int=2), UUID(int=3)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
SERVICE_URL = "https://refinement.example.com"
AUDIENCE = "https://audience.example.com"
GOOGLES_TOKEN = "token-from-google"
UNAVAILABLE = "Refinement is unavailable. Try again later."
NO_SUCH_PAGE = "This page of events can't be opened. Go back to the newest events."
ROUTES = {
    "/refinement/workflows": "/v1/workflows",
    f"/refinement/workflows/{WORKFLOW}": f"/v1/workflows/{WORKFLOW}",
    f"/refinement/workflows/{WORKFLOW}/events": f"/v1/workflows/{WORKFLOW}/events",
    f"/refinement/workflows/{WORKFLOW}/settings": f"/v1/workflows/{WORKFLOW}/settings",
}
ONE = f"/refinement/workflows/{WORKFLOW}"


def _pem(key: Any) -> str:
    """A private key as an env file holds it: a PEM on one line."""
    text = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return text.decode().replace("\n", "\\n")


KEY = Ed25519PrivateKey.generate()


def _workflow(workflow_id: UUID, owner_id: str) -> TraceFolder:
    """One stored workflow."""
    return TraceFolder(
        folder_id=workflow_id, owner_id=owner_id, name="Nightly", created_at=NOW
    )


class Store:
    """Stored rows the access query is really run over, and what happened in order."""

    def __init__(self) -> None:
        """Hold the owner's shared workflow and one of an admin's."""
        self.rows: list[Any] = [
            _workflow(WORKFLOW, OWNER.user_id),
            _workflow(ADMINS_WORKFLOW, ADMIN.user_id),
            TraceFolderShare(folder_id=WORKFLOW, user_id=SHAREE.user_id),
        ]
        self.log: list[str] = []

    async def execute(self, statement: Any) -> Any:
        """The rows read."""
        self.log.append("read")
        return selected_rows(statement, self.rows, now=NOW)

    async def commit(self) -> None:
        """Record that the connection went back."""
        self.log.append("commit")


Answer = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


def _records(request: httpx.Request) -> httpx.Response:
    """The service's answer: a document naming the workflows of the claim it got."""
    return httpx.Response(200, json={"format": 1, "ids": _claim(request)["workflows"]})


def _claim(request: httpx.Request) -> dict[str, Any]:
    """The claim a call carried, once its signature is checked."""
    return jwt.decode(
        request.headers["x-refinement-claim"],
        KEY.public_key(),
        algorithms=["EdDSA"],
        audience="ge-refinement",
    )


class World:
    """The app over stored rows, with a service that records each call it gets."""

    def __init__(self) -> None:
        """A deployed service, set up as production's is, that answers every call."""
        self.store = Store()
        self.calls: list[httpx.Request] = []
        self.answer: Answer = _records
        self.settings: dict[str, Any] = {
            "refinement_service_url": SERVICE_URL,
            "refinement_service_audience": AUDIENCE,
            "refinement_claim_private_key": _pem(KEY),
        }

    async def _service(self, request: httpx.Request) -> httpx.Response:
        """Record one call and answer it."""
        self.store.log.append("call")
        self.calls.append(request)
        reply = self.answer(request)
        return reply if isinstance(reply, httpx.Response) else await reply

    async def get(self, who: Principal, path: str, **sent: Any) -> httpx.Response:
        """What one person's browser gets from the app at *path*."""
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
            return await client.get(path, **sent)


class _Google:
    """Stands in for Google, which gives a token for one audience."""

    def __init__(self, audience: str) -> None:
        """Note who the token is for."""
        self.audience = audience

    async def __call__(self) -> str:
        """A token that says who it is for."""
        return f"{GOOGLES_TOKEN} for {self.audience}"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """An app, a service and Google, all answering."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    return World()


@pytest.mark.parametrize(("path", "asked"), ROUTES.items(), ids=ROUTES.values())
@pytest.mark.parametrize(
    ("viewer", "may_act"), [(OWNER, True), (SHAREE, False)], ids=["owner", "sharee"]
)
async def test_a_call_names_the_viewer_and_the_real_owner(
    world: World, viewer: Principal, may_act: bool, path: str, asked: str
) -> None:
    """Break: the viewer taken for the owner, or someone it is shared with acting."""
    answer = await world.get(viewer, path)
    (call,) = world.calls
    claim = _claim(call)
    assert (call.method, str(call.url)) == ("GET", SERVICE_URL + asked)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        viewer.user_id,
        OWNER.user_id,
        may_act,
        [str(WORKFLOW)],
    )
    document = {"format": 1, "ids": [str(WORKFLOW)]}
    listed = path == "/refinement/workflows"
    assert (answer.status_code, answer.json()) == (
        200,
        [document] if listed else document,
    )


@pytest.mark.parametrize("path", ROUTES, ids=ROUTES.values())
async def test_nothing_the_browser_sends_goes_over(world: World, path: str) -> None:
    """Break: the browser's headers or query passed on, so a session's cookie or a
    claim the browser made up reaches the service."""
    await world.get(
        OWNER,
        path,
        params={"path": "/v1/admin"},
        headers={
            "Authorization": "Bearer session",
            "Cookie": "session=1",
            "X-Refinement-Claim": "made up",
            "X-Other": "1",
        },
    )
    (call,) = world.calls
    own = {"host", "accept", "accept-encoding", "connection", "user-agent"}
    assert set(call.headers) - own == {
        "x-refinement-claim",
        "x-serverless-authorization",
    }
    assert call.headers["x-serverless-authorization"] == (
        f"Bearer {GOOGLES_TOKEN} for {AUDIENCE}"
    )
    assert _claim(call)["sub"] == OWNER.user_id
    assert (call.url.query, call.content) == (b"", b"")


@pytest.mark.parametrize(
    "path",
    [ONE, f"{ONE}/events", f"{ONE}/settings"],
    ids=["records", "events", "settings"],
)
@pytest.mark.parametrize("viewer", [STRANGER, ADMIN], ids=["stranger", "admin"])
async def test_someone_elses_workflow_is_not_found_and_not_asked_for(
    world: World, viewer: Principal, path: str
) -> None:
    """Break: the access rule dropped, or a claim made for a workflow it refused."""
    answer = await world.get(viewer, path)
    assert (answer.status_code, world.calls) == (404, [])


def _settings(*models: str) -> dict[str, Any]:
    """A settings document with an agent's choices, its CLI listing *models*, and one
    plain choice."""
    cli: dict[str, Any] = {"value": "cli-a", "label": "CLI A"}
    if models:
        cli["models"] = [{"value": model, "efforts": ["high"]} for model in models]
    agent = {"cli": "cli-a", "model": "added-by-owner", "effort": "high"}
    return {
        "format": 1,
        "settings": [
            {"name": "agent", "type": "agent", "value": agent, "choices": [cli]},
            {
                "name": "when",
                "type": "choice",
                "value": "now",
                "choices": [{"value": "now", "label": "Now"}],
            },
            {"name": "note", "type": "long_text", "value": None, "choices": None},
        ],
        "setting_texts": [{"lane": None, "field": "note", "value": "Mind the retry."}],
    }


@pytest.mark.parametrize(
    ("viewer", "sent"),
    [(OWNER, ("made-up-model", "added-by-owner")), (SHAREE, ())],
    ids=["owner", "sharee"],
)
async def test_only_the_owner_is_sent_the_models_to_choose_from(
    world: World, viewer: Principal, sent: tuple[str, ...]
) -> None:
    """Break: the service's document passed through, so someone it is shared with reads
    the models the owner added."""
    world.answer = lambda request: httpx.Response(
        200, json=_settings("made-up-model", "added-by-owner")
    )
    answer = await world.get(viewer, f"{ONE}/settings")
    assert (answer.status_code, answer.json()) == (200, _settings(*sent))


@pytest.mark.parametrize(
    ("asked", "sent"),
    [({"lane": "a&b c#1"}, {"lane": "a&b c#1"}), ({"lane": ""}, {}), ({}, {})],
    ids=["a lane", "empty", "the workflow"],
)
async def test_a_lane_is_asked_for_as_one_query_value(
    world: World, asked: dict[str, str], sent: dict[str, str]
) -> None:
    """Break: the lane written into the address, so its name changes what is asked."""
    await world.get(OWNER, f"{ONE}/settings", params=asked)
    (call,) = world.calls
    assert call.url.path == f"/v1/workflows/{WORKFLOW}/settings"
    assert dict(call.url.params) == sent


async def test_a_person_with_no_workflow_gets_an_empty_list_without_a_call(
    world: World,
) -> None:
    """Break: a call with a claim that names nothing."""
    answer = await world.get(STRANGER, "/refinement/workflows")
    assert (answer.status_code, answer.json(), world.calls) == (200, [], [])


async def test_a_list_asks_once_for_each_owner_and_each_200(world: World) -> None:
    """Break: cutting at 200 before grouping, which puts two owners in one claim, not
    cutting, which the service's web server refuses, or giving the documents in the
    order they came back."""

    async def first_is_slowest(request: httpx.Request) -> httpx.Response:
        """Records, the first call's after a moment in which others could overtake."""
        if len(world.calls) == 1:
            await asyncio.sleep(0.05)
        return _records(request)

    world.answer = first_is_slowest
    own = [UUID(int=1000 + n) for n in range(450)]
    shared = [UUID(int=2000 + n) for n in range(2)]
    world.store.rows = [
        *(_workflow(one, OWNER.user_id) for one in own[:300]),
        *(_workflow(one, ADMIN.user_id) for one in shared),
        *(_workflow(one, OWNER.user_id) for one in own[300:]),
        *(TraceFolderShare(folder_id=one, user_id=OWNER.user_id) for one in shared),
    ]
    answer = await world.get(OWNER, "/refinement/workflows")
    claims = [_claim(call) for call in world.calls]
    asked = Counter((c["owner"], c["may_act"], len(c["workflows"])) for c in claims)
    assert asked == {("owner", True, 200): 2, ("owner", True, 50): 1} | {
        ("admin", False, 2): 1
    }
    named = {c["owner"]: set[str]() for c in claims}
    for claim in claims:
        named[claim["owner"]] |= set(claim["workflows"])
    assert named == {"owner": {str(i) for i in own}, "admin": {str(i) for i in shared}}
    assert [document["ids"] for document in answer.json()] == [
        claim["workflows"] for claim in claims
    ]


async def test_one_owner_without_an_answer_makes_the_whole_list_unavailable(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Break: the owners who answered shown alone, so the others' workflows look as if
    refinement were off."""
    world.store.rows.append(
        TraceFolderShare(folder_id=ADMINS_WORKFLOW, user_id=OWNER.user_id)
    )

    def only_the_owners(request: httpx.Request) -> httpx.Response:
        """Records for the owner's own workflows, and a failure for the admin's."""
        failed = _claim(request)["owner"] == ADMIN.user_id
        return httpx.Response(500) if failed else _records(request)

    world.answer = only_the_owners
    answer = await world.get(OWNER, "/refinement/workflows")
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})
    assert "owner=admin: status 500" in caplog.text


def _share_with_the_owner(world: World, owners: int) -> None:
    """Give the owner one workflow of each of so many people: a call for each."""
    world.store.rows = []
    for n in range(owners):
        world.store.rows += [
            _workflow(UUID(int=3000 + n), f"person-{n}"),
            TraceFolderShare(folder_id=UUID(int=3000 + n), user_id=OWNER.user_id),
        ]


async def test_a_long_list_has_one_call_open_at_a_time(world: World) -> None:
    """Break: a call started for every part at once, so someone with many workflows
    opens any number of connections with one request."""
    _share_with_the_owner(world, 12)
    open_calls = most = 0

    async def after_a_moment(request: httpx.Request) -> httpx.Response:
        """Records, after a moment in which any other call could start."""
        nonlocal open_calls, most
        open_calls += 1
        most = max(most, open_calls)
        await asyncio.sleep(0.01)
        open_calls -= 1
        return _records(request)

    world.answer = after_a_moment
    answer = await world.get(OWNER, "/refinement/workflows")
    assert (answer.status_code, len(answer.json()), most) == (200, 12, 1)


async def test_after_a_failure_no_other_call_is_made(world: World) -> None:
    """Break: the rest of a long list still asked for when its answer is already 503."""
    _share_with_the_owner(world, 12)

    def third_fails(request: httpx.Request) -> httpx.Response:
        """A failure for the third call, and records for any other."""
        return httpx.Response(500) if len(world.calls) == 3 else _records(request)

    world.answer = third_fails
    answer = await world.get(OWNER, "/refinement/workflows")
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})
    assert len(world.calls) == 3


async def _too_slow(request: httpx.Request) -> httpx.Response:
    """Records, but long after the limit; without one the test gets them and fails."""
    await asyncio.sleep(2)
    return _records(request)


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    """A service that isn't there."""
    raise httpx.ConnectError(f"no route to {request.url}")


def _says(status: int, code: str) -> Answer:
    """An error in the service's own words."""
    body = {"code": code, "text": "private words"}
    return lambda _request: httpx.Response(status, json=body)


FAILURES: dict[str, tuple[Answer, str]] = {
    "no connection": (_refuse_connection, "the call: ConnectError"),
    "too slow": (_too_slow, "the call: TimeoutError"),
    "Google says no": (
        lambda _r: httpx.Response(403, text="<p>private words"),
        "status 403",
    ),
    "wrong key": (_says(401, "claim_refused"), "status 401 claim_refused"),
    "wrong clock": (_says(401, "claim_expired"), "status 401 claim_expired"),
    "not in the claim": (_says(404, "not_found"), "status 404"),
    "wrong format": (_says(404, "unknown_format"), "status 404"),
    "a claim too long": (_says(400, "bad request"), "status 400"),
    "no database": (_says(503, "unavailable"), "status 503"),
    "a redirect": (
        lambda _r: httpx.Response(302, headers={"Location": "https://private.test"}),
        "status 302",
    ),
    "not JSON": (
        lambda _r: httpx.Response(200, text="private words"),
        "status 200 without a JSON object",
    ),
    "half a character": (
        lambda _r: httpx.Response(200, content=rb'{"note": "private words \ud800"}'),
        "status 200 without a JSON object",
    ),
    "nested too deep": (
        lambda _r: httpx.Response(200, content=b'{"a":' * 3000 + b"1" + b"}" * 3000),
        "status 200 without a JSON object",
    ),
    "not an object": (
        lambda _r: httpx.Response(200, json=["private words"]),
        "status 200 without a JSON object",
    ),
}


def _assert_unavailable(
    answer: httpx.Response, caplog: pytest.LogCaptureFixture, reason: str
) -> None:
    """The page reads one sentence, and the log one line with nothing private in it."""
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})
    (record,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.getMessage() == (
        f"refinement service gave no answer owner=owner: {reason}"
    )
    assert record.exc_info is None


@pytest.mark.parametrize("case", FAILURES)
async def test_a_call_without_an_answer_is_unavailable_and_logs_why(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    """Break: the service's status or text passed on, a redirect followed, a wait
    without a limit, or its address, a claim or a token in the log."""
    if case == "too slow":
        monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)
    world.answer, reason = FAILURES[case]
    answer = await world.get(OWNER, ONE)
    _assert_unavailable(answer, caplog, reason)
    assert len(world.calls) == 1


@pytest.mark.parametrize("slow", [False, True], ids=["refused", "too slow"])
async def test_no_token_from_google_is_unavailable_and_makes_no_call(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    slow: bool,
) -> None:
    """Break: calling without the token, or waiting for Google without a limit."""

    async def no_token(_self: _Google) -> str:
        """Google refusing, or answering long after the limit."""
        if slow:
            await asyncio.sleep(2)
            return GOOGLES_TOKEN
        raise RuntimeError(f"no token for {AUDIENCE}")

    monkeypatch.setattr(_Google, "__call__", no_token)
    if slow:
        monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)
    answer = await world.get(OWNER, ONE)
    kind = "TimeoutError" if slow else "RuntimeError"
    _assert_unavailable(answer, caplog, f"Google's token: {kind}")
    assert world.calls == []


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        (None, "is not set"),
        ("", "is not an Ed25519 PEM key"),
        ("private words", "is not an Ed25519 PEM key"),
        (
            _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
            "is not an Ed25519 PEM key",
        ),
    ],
    ids=["unset", "empty", "not a key", "another kind"],
)
async def test_a_wrong_signing_key_is_unavailable_and_names_the_setting(
    world: World, caplog: pytest.LogCaptureFixture, key: str | None, reason: str
) -> None:
    """Break: a 500, or a claim signed with a kind of key the service refuses."""
    world.settings["refinement_claim_private_key"] = key
    answer = await world.get(OWNER, ONE)
    _assert_unavailable(answer, caplog, f"GE_API_REFINEMENT_CLAIM_PRIVATE_KEY {reason}")
    assert world.calls == []


@pytest.mark.parametrize("path", ROUTES, ids=ROUTES.values())
async def test_without_an_address_the_routes_are_not_there(
    world: World, path: str
) -> None:
    """Break: the check left off a route, so an app without refinement shows errors."""
    world.settings["refinement_service_url"] = ""
    answer = await world.get(OWNER, path)
    assert (answer.status_code, answer.json()) == (404, {"detail": "Not Found"})
    assert world.store.log == []


@pytest.mark.parametrize("path", ROUTES, ids=ROUTES.values())
async def test_the_database_connection_goes_back_before_the_call(
    world: World, path: str
) -> None:
    """Break: calling inside the transaction, so a slow service uses up the pool."""
    await world.get(OWNER, path)
    assert world.store.log == ["read", "commit", "call"]


async def test_a_page_of_events_is_asked_for_by_its_event_and_count(
    world: World,
) -> None:
    """Break: the event or the count left out, so every page is the first."""
    answer = await world.get(
        OWNER, f"{ONE}/events", params={"before": str(EVENT), "limit": 20}
    )
    (call,) = world.calls
    assert answer.status_code == 200
    assert call.url.path == f"/v1/workflows/{WORKFLOW}/events"
    assert dict(call.url.params) == {"before": str(EVENT), "limit": "20"}


@pytest.mark.parametrize(
    "asked",
    [
        {"before": "nonsense"},
        {"before": "a&limit=9/../../admin#x"},
        {"limit": "0"},
        {"limit": "many"},
        {"limit": "9" * 4000},
    ],
    ids=["no id", "another path", "none", "no number", "too large for Postgres"],
)
async def test_a_page_that_cannot_exist_is_refused_without_a_call(
    world: World, asked: dict[str, str]
) -> None:
    """Break: the values taken as any text or any number, and passed on."""
    answer = await world.get(OWNER, f"{ONE}/events", params=asked)
    assert (answer.status_code, world.calls) == (422, [])


@pytest.mark.parametrize(
    ("said", "told"), [(400, 422), (422, 422), (404, 503), (500, 503)]
)
async def test_a_page_the_service_refuses_is_not_an_outage(
    world: World, caplog: pytest.LogCaptureFixture, said: int, told: int
) -> None:
    """Break: a refused page told as "unavailable" with an error line, which alerts the
    operator, or an outage told as a wrong page."""
    world.answer = _says(said, "private words")
    answer = await world.get(OWNER, f"{ONE}/events", params={"before": str(EVENT)})
    if told == 503:
        _assert_unavailable(answer, caplog, f"status {said}")
        return
    assert (answer.status_code, answer.json()) == (told, {"detail": NO_SUCH_PAGE})
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_an_address_that_is_not_one_is_unavailable(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Break: a mistyped address answers 500 and prints itself in the log."""
    world.settings["refinement_service_url"] = "https://refinement.example.com:port"
    answer = await world.get(OWNER, ONE)
    _assert_unavailable(answer, caplog, "the call: InvalidURL")


async def test_a_local_service_is_called_without_googles_token(world: World) -> None:
    """Break: asking Google for a token with no audience, which needs a login."""
    world.settings["refinement_service_audience"] = ""
    world.settings["refinement_service_url"] = "http://localhost:8080/"
    answer = await world.get(OWNER, ONE)
    (call,) = world.calls
    assert answer.status_code == 200
    assert str(call.url) == f"http://localhost:8080/v1/workflows/{WORKFLOW}"
    assert "x-serverless-authorization" not in call.headers


@pytest.mark.parametrize(
    ("url", "audience", "warned"),
    [
        (SERVICE_URL, "", 1),
        (SERVICE_URL, AUDIENCE, 0),
        ("http://localhost:8080", "", 0),
        ("", "", 0),
    ],
    ids=["no audience", "production", "local", "off"],
)
async def test_the_app_says_at_start_that_the_audience_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    url: str,
    audience: str,
    warned: int,
) -> None:
    """Break: a deployed service set up without its audience is first noticed by a
    person who reads "unavailable"."""

    def stop(_settings: Any) -> None:
        """End the start here, before it reaches anything outside this process."""
        raise RuntimeError("far enough")

    monkeypatch.setenv("GE_API_DATABASE_URL", database_url())
    monkeypatch.setattr(main_module, "build_object_storage", stop)
    settings = ApiSettings(
        _env_file=None, refinement_service_url=url, refinement_service_audience=audience
    )
    app = main_module.create_app(settings)
    with pytest.raises(RuntimeError, match="far enough"):
        async with main_module.lifespan(app):
            pass
    named = "GE_API_REFINEMENT_SERVICE_AUDIENCE is empty"
    assert caplog.text.count(named) == warned
    assert isinstance(app.state.refinement_service, RefinementService)
