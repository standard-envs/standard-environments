"""Whose refinement records the app asks for, and what a page is told when it can't."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from refinement_store_support import Found
from selected_reads_support import selected_rows

import ge_api.main as main_module
from ge_api import deps
from ge_api.db.tables import (
    DataRemoval,
    RefinementRound,
    TraceFolder,
    TraceFolderShare,
    TraceRun,
)
from ge_api.routers import refinement
from ge_api.services import refinement_service
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_api.testing import test_database_url as database_url
from ge_core.ports.identity import Principal, Role

NOW = datetime(2026, 12, 22, tzinfo=UTC)
WORKFLOW, ADMINS_WORKFLOW = UUID(int=1), UUID(int=2)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
SERVICE_URL = "https://refinement.example.com"
AUDIENCE = "https://audience.example.com"
GOOGLES_TOKEN = "token-from-google"
UNAVAILABLE = "Refinement is unavailable. Try again later."
LIST_ROUTES = {
    "/refinement/workflows": "/v1/workflows",
    "/refinement/refinements": "/v1/refinements",
}
ROUTES = {
    **LIST_ROUTES,
    f"/refinement/workflows/{WORKFLOW}": f"/v1/workflows/{WORKFLOW}",
    f"/refinement/workflows/{WORKFLOW}/settings": f"/v1/workflows/{WORKFLOW}/settings",
    f"/refinement/workflows/{WORKFLOW}/rounds/shop-web-1": "/v1/rounds/shop-web-1",
}
ONE = f"/refinement/workflows/{WORKFLOW}"
HOSTED_ROUND = "shop-web-1"
APP_ROUND = UUID("4576d795-72b3-5c29-ad66-320a4b334f38")
ROUND_PATH = f"{ONE}/rounds/{HOSTED_ROUND}"
HISTORICAL = {
    "full_name": "example/original",
    "folder": "deep/evals",
    "commit": "f" * 40,
}
HOSTED_REPOSITORY = {"full_name": "example/other", "folder": "", "commit": "a" * 40}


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

    async def execute(self, statement: Any) -> Found:
        """The rows read."""
        self.log.append("read")
        return Found(selected_rows(statement, self.rows, now=NOW))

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


def test_runbook_distinguishes_claim_key_from_database_routes() -> None:
    """The claim-key outage description identifies the unaffected database API."""
    path = Path(__file__).resolve().parents[3] / "okf/runbooks/refinement-service.md"
    row = next(
        line
        for line in path.read_text().splitlines()
        if line.startswith("| `GE_API_REFINEMENT_CLAIM_PRIVATE_KEY` |")
    )
    assert "calls to the refinement service answer 503" in row
    assert "`/refinement/workflows/{id}/database` remains available" in row


@pytest.mark.parametrize(("path", "asked"), ROUTES.items(), ids=ROUTES.values())
@pytest.mark.parametrize(
    ("viewer", "may_act"), [(OWNER, True), (SHAREE, False)], ids=["owner", "sharee"]
)
async def test_a_call_names_the_viewer_and_the_real_owner(
    world: World, viewer: Principal, may_act: bool, path: str, asked: str
) -> None:
    """Break: the viewer taken for the owner, or someone it is shared with acting."""
    answer = await world.get(viewer, path)
    assert answer.status_code == 200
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
    assert answer.json() == ([document] if path in LIST_ROUTES else document)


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
    [ONE, f"{ONE}/events", f"{ONE}/settings", f"{ONE}/rounds/shop-web-1"],
    ids=["records", "events", "settings", "round"],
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


@pytest.mark.parametrize(
    "lane",
    ["a/b", "/Users/made-up", "~made-up/x", r"C:\Users\made-up", "a\0b"],
    ids=["a path", "a home", "someone's home", "a Windows home", "NUL"],
)
async def test_a_lane_the_service_would_refuse_is_never_asked_for(
    world: World, lane: str
) -> None:
    """Break: the lane taken as any text, so the service's refusal of it reads as an
    outage. These are the kinds of name it refuses, beside the empty one."""
    answer = await world.get(OWNER, f"{ONE}/settings", params={"lane": lane})
    assert (answer.status_code, world.calls) == (422, [])


@pytest.mark.parametrize("path", LIST_ROUTES, ids=LIST_ROUTES.values())
async def test_a_person_with_no_workflow_gets_an_empty_list_without_a_call(
    world: World, path: str
) -> None:
    """Break: a call with a claim that names nothing."""
    answer = await world.get(STRANGER, path)
    assert (answer.status_code, answer.json(), world.calls) == (200, [], [])


@pytest.mark.parametrize(
    ("path", "owned_count", "batches"),
    [
        ("/refinement/workflows", 450, {200: 2, 50: 1}),
        ("/refinement/refinements", 201, {200: 1, 1: 1}),
    ],
)
async def test_a_list_asks_once_for_each_owner_and_each_200(
    world: World, path: str, owned_count: int, batches: dict[int, int]
) -> None:
    """Break: cutting at 200 before grouping, which puts two owners in one claim, not
    cutting, which the service's web server refuses, or giving the documents in the
    order they came back."""

    async def first_is_slowest(request: httpx.Request) -> httpx.Response:
        """Records, the first call's after a moment in which others could overtake."""
        if len(world.calls) == 1:
            await asyncio.sleep(0.05)
        return _records(request)

    world.answer = first_is_slowest
    own = [UUID(int=1000 + n) for n in range(owned_count)]
    shared = [UUID(int=2000 + n) for n in range(2)]
    world.store.rows = [
        *(_workflow(one, OWNER.user_id) for one in own[:199]),
        *(_workflow(one, ADMIN.user_id) for one in shared),
        *(_workflow(one, OWNER.user_id) for one in own[199:]),
        *(TraceFolderShare(folder_id=one, user_id=OWNER.user_id) for one in shared),
        _workflow(UUID(int=3000), ADMIN.user_id),
    ]
    answer = await world.get(OWNER, path)
    assert answer.status_code == 200
    assert all(call.url.path == LIST_ROUTES[path] for call in world.calls)
    claims = [_claim(call) for call in world.calls]
    asked = Counter((c["owner"], c["may_act"], len(c["workflows"])) for c in claims)
    assert asked == {
        ("owner", True, size): count for size, count in batches.items()
    } | {("admin", False, 2): 1}
    named = {c["owner"]: set[str]() for c in claims}
    for claim in claims:
        named[claim["owner"]] |= set(claim["workflows"])
    assert named == {"owner": {str(i) for i in own}, "admin": {str(i) for i in shared}}
    assert [document["ids"] for document in answer.json()] == [
        claim["workflows"] for claim in claims
    ]


@pytest.mark.parametrize("path", LIST_ROUTES, ids=LIST_ROUTES.values())
async def test_one_owner_without_an_answer_makes_the_whole_list_unavailable(
    world: World, caplog: pytest.LogCaptureFixture, path: str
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
    answer = await world.get(OWNER, path)
    assert [_claim(call)["owner"] for call in world.calls] == ["owner", "admin"]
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


def _stored_round(**scope: Any) -> RefinementRound:
    """An admitted round whose source has since disconnected."""
    values = {
        "round_id": APP_ROUND,
        "workflow_id": WORKFLOW,
        "user_id": OWNER.user_id,
        "source_id": None,
        "github_repo_id": 1001,
        "full_name": HISTORICAL["full_name"],
        "folder": HISTORICAL["folder"],
        "commit_sha": HISTORICAL["commit"],
        "lane": "web",
        "created_at": NOW,
    }
    return RefinementRound(**(values | scope))


def _round_document(*, app_round_id: UUID = APP_ROUND) -> dict[str, Any]:
    """The hosted records that tie a selected lane round to its app admission."""
    return {
        "format": 1,
        "rounds": [
            {
                "id": HOSTED_ROUND,
                "kind": "lane",
                "workflow": str(WORKFLOW),
                "lane": "web",
                "run": "monday",
                "retry_of": None,
            }
        ],
        "details": [
            {
                "round": HOSTED_ROUND,
                "app_round_id": str(app_round_id),
                "plan_versions": 0,
            }
        ],
        "pull_requests": [{"round": HOSTED_ROUND, "url": None}],
    }


async def test_selected_round_shows_the_historical_repository(world: World) -> None:
    """The detail uses the pin even after the original source disconnects."""
    world.store.rows.extend(
        [
            _stored_round(),
            TraceRun(
                run_id=UUID(int=3),
                workflow_id=WORKFLOW,
                lane="web",
                folder="monday",
                name="Monday checks",
                started_at=NOW,
                last_event_at=NOW,
                ended_at=NOW,
            ),
        ]
    )
    document = _round_document()
    world.answer = lambda _request: httpx.Response(
        200, json={**document, "round_repository": HOSTED_REPOSITORY}
    )

    answer = await world.get(OWNER, ROUND_PATH)

    document["rounds"][0]["run_name"] = "Monday checks"
    assert (answer.status_code, answer.json()) == (
        200,
        {**document, "round_repository": HISTORICAL},
    )


@pytest.mark.parametrize(
    "scope",
    [
        {"round_id": UUID(int=9)},
        {"workflow_id": ADMINS_WORKFLOW},
        {"workflow_id": None},
        {"user_id": ADMIN.user_id},
        {"lane": "other"},
    ],
    ids=["round-id", "workflow", "deleted-workflow", "owner", "lane"],
)
async def test_repository_pin_requires_exact_scope(
    world: World, scope: dict[str, Any]
) -> None:
    """A candidate that differs on one scope field cannot supply the target."""
    world.store.rows.append(_stored_round(**scope))
    document = _round_document()
    world.answer = lambda _request: httpx.Response(
        200, json={**document, "round_repository": HOSTED_REPOSITORY}
    )

    answer = await world.get(OWNER, ROUND_PATH)

    assert (answer.status_code, answer.json()) == (200, document)


async def test_explicit_master_uses_the_lane_less_repository_pin(world: World) -> None:
    """An explicitly lane-less master retains an empty folder for the full repo."""
    world.store.rows.append(_stored_round(lane="", folder=""))
    document = _round_document()
    document["rounds"][0].update(kind="master", lane=None, run=None)
    world.answer = lambda _request: httpx.Response(200, json=document)

    answer = await world.get(OWNER, ROUND_PATH)

    assert (answer.status_code, answer.json()) == (
        200,
        {**document, "round_repository": {**HISTORICAL, "folder": ""}},
    )


@pytest.mark.parametrize("kind", ["lane", "custom"])
async def test_the_selected_retry_or_custom_round_uses_its_own_pin(
    world: World, kind: str
) -> None:
    """Use the opened round's app ID without substituting its source round's pin."""
    retry = UUID("684ecb2d-58e5-55e8-bbeb-091f365d8051")
    world.store.rows.extend(
        [_stored_round(full_name="example/source"), _stored_round(round_id=retry)]
    )
    document = _round_document(app_round_id=retry)
    document["rounds"][0].update(
        kind=kind, retry_of="older-round" if kind == "lane" else None
    )
    world.answer = lambda _request: httpx.Response(200, json=document)

    answer = await world.get(OWNER, ROUND_PATH)

    assert (answer.status_code, answer.json()) == (
        200,
        {**document, "round_repository": HISTORICAL},
    )


@pytest.mark.parametrize(
    ("target", "key", "value"),
    [
        ("rounds", "lane", None),
        ("rounds", "workflow", str(ADMINS_WORKFLOW)),
        ("rounds", "id", "other-round"),
        ("details", "round", "other-round"),
        ("details", "app_round_id", "invalid"),
    ],
    ids=["null-lane", "hosted-workflow", "hosted-id", "detail-id", "malformed-uuid"],
)
async def test_invalid_hosted_scope_cannot_supply_a_repository(
    world: World, target: str, key: str, value: str | None
) -> None:
    """An unusable hosted join key leaves the received round detail readable."""
    lane = "" if key == "lane" else "web"
    world.store.rows.append(_stored_round(lane=lane))
    document = _round_document()
    document[target][0][key] = value
    world.answer = lambda _request: httpx.Response(200, json=document)

    answer = await world.get(OWNER, ROUND_PATH)

    assert (answer.status_code, answer.json()) == (200, document)


@pytest.mark.parametrize("missing", ["lane", "app_round_id", "details"])
async def test_older_rounds_remain_readable_without_a_repository(
    world: World, missing: str
) -> None:
    """Require explicit hosted round fields even when another field names a target."""
    world.store.rows.append(_stored_round(lane="" if missing == "lane" else "web"))
    document = _round_document()
    document["rounds"][0]["kind"] = "master" if missing == "lane" else "lane"
    fields = {"lane": document["rounds"][0], "app_round_id": document["details"][0]}
    del fields.get(missing, document)[missing]
    world.answer = lambda _request: httpx.Response(
        200, json={**document, "round_repository": HOSTED_REPOSITORY}
    )

    answer = await world.get(OWNER, ROUND_PATH)

    assert (answer.status_code, answer.json()) == (200, document)


async def test_shared_round_uses_owners_history_until_share_is_revoked(
    world: World,
) -> None:
    """Current workflow access gates the signed round read and its saved target."""
    world.store.rows.extend(
        [_stored_round(), _stored_round(round_id=UUID(int=9), user_id=SHAREE.user_id)]
    )

    def service_reply(request: httpx.Request) -> httpx.Response:
        """Mirror the hosted split between owner-only and shared records."""
        claim = _claim(request)
        assert claim["owner"] == OWNER.user_id
        document = _round_document()
        document["rounds"][0]["actions"] = (
            [{"name": "comment"}] if claim["may_act"] else []
        )
        document["detail_texts"] = (
            [{"goal": "Private draft"}] if claim["may_act"] else []
        )
        return httpx.Response(200, json=document)

    world.answer = service_reply
    owner = (await world.get(OWNER, ROUND_PATH)).json()
    shared = await world.get(SHAREE, ROUND_PATH)
    assert owner["detail_texts"] == [{"goal": "Private draft"}]
    assert shared.status_code == 200
    assert shared.json()["round_repository"] == owner["round_repository"] == HISTORICAL
    assert shared.json()["detail_texts"] == []
    assert shared.json()["rounds"][0]["actions"] == []

    world.store.rows = [
        row for row in world.store.rows if not isinstance(row, TraceFolderShare)
    ]
    world.store.log.clear()
    world.calls.clear()
    revoked = await world.get(SHAREE, ROUND_PATH)

    assert (revoked.status_code, revoked.json()) == (
        404,
        {"detail": "Workflow not found"},
    )
    assert world.store.log == ["read", "commit"]
    assert world.calls == []


async def test_a_round_the_service_does_not_have_is_not_found(world: World) -> None:
    """Break: the service's 404 for a round read as the service being away."""
    world.answer = _refuses(404, "not_found")
    answer = await world.get(OWNER, f"{ONE}/rounds/shop-web-1")
    assert (answer.status_code, answer.json()) == (404, {"detail": "Plan not found"})


async def test_a_round_from_a_service_of_another_format_is_unavailable(
    world: World,
) -> None:
    """Break: any 404 read as a missing plan, so a mismatched service looks empty."""
    world.answer = _refuses(404, "unknown_format")
    answer = await world.get(OWNER, f"{ONE}/rounds/shop-web-1")
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})


@pytest.mark.parametrize(
    "round_id", ["Shop-1", "..%2Fworkflows", "%2e%2e", "a%3Fb", ".hidden"]
)
async def test_an_id_no_round_has_reaches_no_other_address(
    world: World, round_id: str
) -> None:
    """Break: the id put into the service's address unchecked."""
    answer = await world.get(OWNER, f"{ONE}/rounds/{round_id}")
    assert (answer.status_code, world.calls) == (404, [])


def _refuses(status: int, code: str) -> Answer:
    """A refusal as the service writes one."""
    return lambda _request: httpx.Response(status, json={"error": code})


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


@pytest.mark.parametrize("path", [*ROUTES, f"{ONE}/events"])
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


async def test_open_lane_removal_is_filtered_from_workflow_and_card_reads(
    world: World,
) -> None:
    """Deleting lanes disappear immediately from workflow, card, and round reads."""
    world.store.rows.extend(
        [
            DataRemoval(
                removal_id=UUID(int=90),
                scope="lane",
                owner_id=OWNER.user_id,
                workflow_id=WORKFLOW,
                lane="mac",
                remove_at=NOW,
                attempts=0,
                created_at=NOW,
            ),
            DataRemoval(
                removal_id=UUID(int=91),
                scope="lane",
                owner_id=OWNER.user_id,
                workflow_id=WORKFLOW,
                lane="off-lane",
                remove_at=NOW,
                attempts=0,
                created_at=NOW,
            ),
            DataRemoval(
                removal_id=UUID(int=92),
                scope="lane",
                owner_id=OWNER.user_id,
                workflow_id=WORKFLOW,
                lane="orphan-lane",
                remove_at=NOW,
                attempts=0,
                created_at=NOW,
            ),
        ]
    )
    wf_id = str(WORKFLOW)
    workflow_doc = {
        "workflows": [
            {
                "id": wf_id,
                "status": "on",
                "lanes": 3,
                "lanes_on": 2,
                "runs": 7,
                "open": 3,
                "active": [
                    {"kind": "round", "lane": "mac", "phase": "plan"},
                    {"kind": "round", "lane": "linux", "phase": "plan"},
                ],
                "review": [
                    {"kind": "round", "lane": "mac"},
                    {"kind": "round", "lane": "linux"},
                ],
                "group": {
                    "number": 1,
                    "done": [
                        {"lane": "mac", "round": "r-mac"},
                        {"lane": "linux", "round": "r-linux"},
                    ],
                    "review": [],
                    "waiting": [],
                    "failed": [],
                    "missing": ["mac", "linux"],
                },
            }
        ],
        "lanes": [
            {"workflow": wf_id, "name": "mac", "on": True, "runs": 2, "open": 1},
            {"workflow": wf_id, "name": "off-lane", "on": False, "runs": 3, "open": 3},
            {"workflow": wf_id, "name": "linux", "on": True, "runs": 1, "open": 2},
        ],
        "runs": [
            {"workflow": wf_id, "lane": "mac", "name": "r1"},
            {"workflow": wf_id, "lane": "orphan-lane", "name": "r-orphan"},
            {"workflow": wf_id, "lane": "linux", "name": "r2"},
        ],
        "rounds": [
            {
                "id": "r-mac",
                "workflow": wf_id,
                "kind": "lane",
                "lane": "mac",
                "sources": [],
            },
            {
                "id": "r-linux",
                "workflow": wf_id,
                "kind": "lane",
                "lane": "linux",
                "sources": [],
            },
            {
                "id": "r-master",
                "workflow": wf_id,
                "kind": "master",
                "lane": None,
                "sources": [{"lane": "mac", "run": "f1", "round": "r-mac"}],
            },
        ],
        "tracker": [
            {"round": "r-mac", "role": "planner"},
            {"round": "r-linux", "role": "planner"},
            {"round": "r-master", "role": "planner"},
        ],
    }
    world.answer = lambda _r: httpx.Response(200, json=workflow_doc)
    one = (await world.get(OWNER, ONE)).json()
    assert [lane["name"] for lane in one["lanes"]] == ["linux"]
    assert [run["lane"] for run in one["runs"]] == ["linux"]
    assert [r["id"] for r in one["rounds"]] == ["r-linux"]
    assert [t["round"] for t in one["tracker"]] == ["r-linux"]
    summary = one["workflows"][0]
    assert (
        summary["lanes"],
        summary["lanes_on"],
        summary["runs"],
        summary["open"],
    ) == (
        1,
        1,
        1,
        2,
    )
    assert [a["lane"] for a in summary["active"]] == ["linux"]
    assert [r["lane"] for r in summary["review"]] == ["linux"]
    assert summary["group"]["done"] == [{"lane": "linux", "round": "r-linux"}]
    assert summary["group"]["missing"] == ["linux"]

    listed = (await world.get(OWNER, "/refinement/workflows")).json()
    assert [lane["name"] for lane in listed[0]["lanes"]] == ["linux"]

    cards_doc = {
        "format": 1,
        "cards": [
            {"workflow": wf_id, "rounds": ["r-mac"], "latest": "r-mac"},
            {"workflow": wf_id, "rounds": ["r-master"], "latest": "r-master"},
            {
                "workflow": wf_id,
                "rounds": ["r-mac", "r-linux-new", "r-linux-old"],
                "latest": "r-mac",
            },
        ],
        "card_texts": [
            {"round": "r-mac", "title": "Mac"},
            {"round": "r-master", "title": "Master"},
            {"round": "r-linux-new", "title": "Linux new"},
            {"round": "r-linux-old", "title": "Linux old"},
        ],
        "rounds": [
            *workflow_doc["rounds"],
            {
                "id": "r-linux-new",
                "workflow": wf_id,
                "kind": "lane",
                "lane": "linux",
                "sources": [],
            },
            {
                "id": "r-linux-old",
                "workflow": wf_id,
                "kind": "lane",
                "lane": "linux",
                "sources": [],
            },
        ],
        "refinements": [
            {"id": "ref-mac", "workflow": wf_id, "lane": "mac"},
            {"id": "ref-linux", "workflow": wf_id, "lane": "linux"},
        ],
        "refinement_texts": [
            {"workflow": wf_id, "id": "ref-mac"},
            {"workflow": wf_id, "id": "ref-linux"},
        ],
    }
    world.answer = lambda _r: httpx.Response(200, json=cards_doc)
    cards = (await world.get(OWNER, "/refinement/refinements")).json()[0]
    assert cards["cards"] == [
        {
            "workflow": wf_id,
            "rounds": ["r-linux-new", "r-linux-old"],
            "latest": "r-linux-new",
        }
    ]
    assert [t["round"] for t in cards["card_texts"]] == ["r-linux-new", "r-linux-old"]
    assert [r["id"] for r in cards["rounds"]] == [
        "r-linux",
        "r-linux-new",
        "r-linux-old",
    ]
    assert [r["id"] for r in cards["refinements"]] == ["ref-linux"]
    assert [t["id"] for t in cards["refinement_texts"]] == ["ref-linux"]

    rounds_list: list[dict[str, Any]] = workflow_doc["rounds"]  # type: ignore[assignment]
    for hidden in (rounds_list[0], rounds_list[2]):

        def _one_round(
            _r: httpx.Request, item: dict[str, Any] = hidden
        ) -> httpx.Response:
            """Return one hosted round record."""
            return httpx.Response(200, json={"rounds": [item]})

        world.answer = _one_round
        missing = await world.get(OWNER, f"{ONE}/rounds/{hidden['id']}")
        assert (missing.status_code, missing.json()) == (
            404,
            {"detail": "Plan not found"},
        )

    world.answer = lambda _r: httpx.Response(200, json={"rounds": [rounds_list[1]]})
    visible = await world.get(OWNER, f"{ONE}/rounds/r-linux")
    assert visible.status_code == 200

    # Pull-request, eval-form, and lane-scoped settings reads also 404 while deleting.
    world.answer = lambda _r: httpx.Response(200, json={"rounds": [rounds_list[0]]})
    assert (
        await world.get(OWNER, f"{ONE}/rounds/r-mac/pull-request")
    ).status_code == 404
    assert (await world.get(OWNER, f"{ONE}/rounds/r-mac/eval-form")).status_code == 404
    world.calls.clear()
    settings_hidden = await world.get(OWNER, f"{ONE}/settings?lane=mac")
    assert (settings_hidden.status_code, world.calls) == (404, [])
    world.answer = lambda _r: httpx.Response(200, json={"settings": []})
    assert (await world.get(OWNER, f"{ONE}/settings?lane=linux")).status_code == 200
    assert (await world.get(OWNER, f"{ONE}/settings")).status_code == 200
