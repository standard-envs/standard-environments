"""The owner reads scoped refinement logs through the app's service claim."""

from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from test_refinement_presses import Rows
from test_refinement_routes import (
    ADMIN,
    NOW,
    OWNER,
    SHAREE,
    STRANGER,
    UNAVAILABLE,
    WORKFLOW,
    World,
    _claim,
    _Google,
)

from ge_api import deps
from ge_api.db.tables import DataRemoval
from ge_api.services import refinement_service
from ge_core.ports.identity import Principal

PATH = f"/refinement/workflows/{WORKFLOW}/refinement-logs"
UPSTREAM = f"/v1/workflows/{WORKFLOW}/refinement-logs"
ROUND = "shop-web-1"
REQUEST = str(UUID(int=42))
LANE = "build & test"
RUN = "2026-12-30-194000-86bed8a3"
AT = "2026-12-30T19:40:00Z"
DOCUMENT = {
    "format": 1,
    "refinement_logs": {
        "progress": [{"phase": "plan", "at": AT, "text": "Agent started"}],
        "activity": [{"phase": "build", "text": "Build ended"}],
        "batch": {"state": "FAILED", "timestamps": {"RUNNING": AT}},
    },
}


@pytest.fixture
def logs_world(monkeypatch: pytest.MonkeyPatch) -> World:
    """Keep production session-key detection and claim signing on the route."""
    world = World()
    world.store = Rows()
    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="se_"))
    )
    monkeypatch.setattr(deps, "get_services", lambda _request: services)
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    world.answer = lambda _request: httpx.Response(
        200, json=DOCUMENT, headers={"Cache-Control": "no-store"}
    )
    return world


@pytest.mark.parametrize(
    "params",
    [{"round_id": ROUND}, {"request_id": REQUEST}, {"lane": LANE, "run": RUN}],
    ids=["round", "request", "run"],
)
async def test_owner_reads_refinement_logs_for_one_subject(
    logs_world: World, params: dict[str, str]
) -> None:
    """All three selectors carry the same workflow-scoped owner claim."""
    answer = await logs_world.get(OWNER, PATH, params=params)
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    assert answer.json() == DOCUMENT
    (call,) = logs_world.calls
    assert (call.method, call.url.path, dict(call.url.params)) == (
        "GET",
        UPSTREAM,
        params,
    )
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [str(WORKFLOW)],
    )


@pytest.mark.parametrize("viewer", [SHAREE, STRANGER, ADMIN])
async def test_refinement_logs_hide_other_peoples_workflows(
    logs_world: World, viewer: Principal
) -> None:
    """A share or admin role gives no access to an owner's logs."""
    answer = await logs_world.get(viewer, PATH, params={"round_id": ROUND})
    assert (answer.status_code, answer.json(), logs_world.calls) == (
        404,
        {"detail": "Workflow not found"},
        [],
    )


async def test_owner_api_key_cannot_read_refinement_logs(logs_world: World) -> None:
    """The owner's API key cannot stand in for a browser session."""
    answer = await logs_world.get(
        OWNER,
        PATH,
        params={"round_id": ROUND},
        headers={"Authorization": "Bearer se_test_only"},
    )
    assert (answer.status_code, logs_world.calls) == (403, [])


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"round_id": ROUND, "request_id": REQUEST},
        {"round_id": ROUND, "lane": LANE, "run": RUN},
        {"request_id": REQUEST, "lane": LANE, "run": RUN},
        {"lane": LANE},
        {"run": RUN},
        {"lane": LANE, "run": ""},
        {"lane": "some/path", "run": RUN},
        {"lane": LANE, "run": r"some\path"},
        {"request_id": "not-a-uuid"},
        {"round_id": "some/path"},
    ],
)
async def test_bad_log_selectors_are_rejected_before_forwarding(
    logs_world: World, params: dict[str, str]
) -> None:
    """A missing, mixed or malformed selector stays at the app boundary."""
    answer = await logs_world.get(OWNER, PATH, params=params)
    assert (answer.status_code, logs_world.calls) == (422, [])


@pytest.mark.parametrize(
    ("upstream", "reason", "detail"),
    [
        (403, "owner_only", "Refinement logs are owner-only"),
        (404, "not_found", "Refinement logs not found"),
        (422, "bad_request", "Invalid refinement logs selector"),
        (503, "unavailable", UNAVAILABLE),
    ],
)
async def test_logs_refusals_use_app_messages(
    logs_world: World, upstream: int, reason: str, detail: str
) -> None:
    """Errors retain their status and use fixed public messages."""
    logs_world.answer = lambda _request: httpx.Response(
        upstream, json={"error": reason, "summary": "internal details"}
    )
    answer = await logs_world.get(OWNER, PATH, params={"round_id": ROUND})
    assert (answer.status_code, answer.json()) == (upstream, {"detail": detail})


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(403, html="<h1>Forbidden</h1>"),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(404, json={"error": "unknown_format"}),
        httpx.Response(422, json={"error": "owner_only"}),
    ],
    ids=["platform refusal", "unknown route", "wrong format", "mismatched status"],
)
async def test_non_contract_refusals_are_service_failures(
    logs_world: World, reply: httpx.Response
) -> None:
    """Unexpected errors appear as service outages."""
    logs_world.answer = lambda _request: reply
    answer = await logs_world.get(OWNER, PATH, params={"round_id": ROUND})
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"detail": "internal details"},
        {**DOCUMENT, "format": 2},
        {**DOCUMENT, "format": True},
        {"format": 1, "refinement_logs": {"progress": []}},
        {"format": 1, "refinement_logs": {"progress": {}, "activity": []}},
        {
            "format": 1,
            "refinement_logs": {
                "progress": [{"phase": "plan", "text": "Agent started"}],
                "activity": [],
            },
        },
        {
            "format": 1,
            "refinement_logs": {
                "progress": [],
                "activity": [{"phase": "build", "text": 42}],
            },
        },
        {
            "format": 1,
            "refinement_logs": {
                "progress": [],
                "activity": [],
                "batch": {"state": "RUNNING", "timestamps": [AT]},
            },
        },
    ],
    ids=[
        "empty object",
        "detail envelope",
        "wrong format",
        "boolean format",
        "missing activity",
        "non-array progress",
        "progress without time",
        "non-text activity",
        "batch timestamps list",
    ],
)
async def test_malformed_success_is_a_service_failure(
    logs_world: World, document: dict[str, object]
) -> None:
    """A successful HTTP status still requires a Logs document."""
    logs_world.answer = lambda _request: httpx.Response(200, json=document)
    answer = await logs_world.get(OWNER, PATH, params={"round_id": ROUND})
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})


async def test_valid_logs_preserve_added_fields(logs_world: World) -> None:
    """A later compatible response can add fields at any level."""
    document = {
        "format": 1,
        "display": "Logs",
        "refinement_logs": {
            "progress": [{"phase": "plan", "text": "Queued", "at": AT, "step": 1}],
            "activity": [],
            "batch": {"state": "RUNNING", "timestamps": {}, "created_at": AT},
            "finished": False,
        },
    }
    logs_world.answer = lambda _request: httpx.Response(200, json=document)
    answer = await logs_world.get(OWNER, PATH, params={"round_id": ROUND})
    assert (answer.status_code, answer.json(), answer.headers["cache-control"]) == (
        200,
        document,
        "no-store",
    )


async def test_logs_return_unavailable_when_the_service_cannot_be_reached(
    logs_world: World,
) -> None:
    """A connection failure yields the same public response as a service outage."""

    def unavailable(request: httpx.Request) -> httpx.Response:
        """Simulate a refused connection to the service."""
        raise httpx.ConnectError("internal details", request=request)

    logs_world.answer = unavailable
    answer = await logs_world.get(OWNER, PATH, params={"round_id": ROUND})
    assert (answer.status_code, answer.json()) == (503, {"detail": UNAVAILABLE})


@pytest.fixture
def removing_lane(logs_world: World) -> World:
    """An open removal still waiting for the refinement service."""
    logs_world.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=90),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane=LANE,
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )
    return logs_world


async def test_logs_for_a_deleted_lane_run_stay_hidden(removing_lane: World) -> None:
    """An explicit lane selector is refused before any service call."""
    answer = await removing_lane.get(OWNER, PATH, params={"lane": LANE, "run": RUN})
    assert (answer.status_code, answer.json(), removing_lane.calls) == (
        404,
        {"detail": "Refinement logs not found"},
        [],
    )


@pytest.mark.parametrize(
    ("kind", "lane", "sources", "expected"),
    [
        ("lane", LANE, [], 404),
        ("master", None, [{"lane": LANE, "run": RUN}], 404),
        ("lane", "other lane", [], 200),
    ],
    ids=["deleted lane", "deleted master source", "another lane"],
)
async def test_round_logs_follow_open_lane_removal(
    removing_lane: World,
    kind: str,
    lane: str | None,
    sources: list[dict[str, str]],
    expected: int,
) -> None:
    """A pending lane removal also hides associated rounds."""
    round_path = f"/v1/rounds/{ROUND}"

    def answer(request: httpx.Request) -> httpx.Response:
        """Provide the round metadata used to decide whether to fetch Logs."""
        if request.url.path == round_path:
            return httpx.Response(
                200,
                json={
                    "format": 1,
                    "rounds": [
                        {
                            "id": ROUND,
                            "kind": kind,
                            "workflow": str(WORKFLOW),
                            "lane": lane,
                            "sources": sources,
                        }
                    ],
                },
            )
        return httpx.Response(200, json=DOCUMENT)

    removing_lane.answer = answer
    reply = await removing_lane.get(OWNER, PATH, params={"round_id": ROUND})
    assert reply.status_code == expected
    assert [call.url.path for call in removing_lane.calls] == (
        [round_path, UPSTREAM] if expected == 200 else [round_path]
    )
