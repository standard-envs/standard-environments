"""The owner-only Eval library routes: forwarded filters, validation and refusals."""

from __future__ import annotations

import httpx
import pytest
from test_refinement_routes import (
    OWNER,
    SERVICE_URL,
    STRANGER,
    UNAVAILABLE,
    World,
    _claim,
    world,
)

from ge_core.ports.identity import Principal

__all__ = ["world"]

LIBRARY = "/refinement/eval-library"
TASK = "cd14d2fa-f954-5a59-9c54-2d8aba279e27"
ONE = f"{LIBRARY}/{TASK}"
NOT_FOUND = (404, b'{"detail":"Eval not found"}')
LIST_DOCUMENT = {
    "format": 1,
    "library_tasks": [{"id": TASK}],
    "library_projects": [],
    "total": 1,
    "next": None,
}
DETAIL_DOCUMENT = {
    "format": 1,
    "library_tasks": [{"id": TASK}],
    "evals": [],
    "tasks": [],
    "gates": [],
    "library_files": [],
}


@pytest.mark.parametrize(
    ("path", "asked", "document"),
    [
        (LIBRARY, "/v1/eval-library", LIST_DOCUMENT),
        (ONE, f"/v1/eval-library/{TASK}", DETAIL_DOCUMENT),
    ],
    ids=["list", "detail"],
)
@pytest.mark.parametrize("who", [OWNER, STRANGER], ids=["owner", "stranger"])
async def test_a_library_read_claims_the_caller_as_owner_and_no_workflow(
    world: World,
    who: Principal,
    path: str,
    asked: str,
    document: dict[str, object],
) -> None:
    """Break: a workflow claim or another owner named, leaking another library."""
    world.answer = lambda _request: httpx.Response(200, json=document)
    answer = await world.get(
        who, path, params={"owner": "forged", "workflows": "forged"}
    )

    (call,) = world.calls
    claim = _claim(call)
    assert (call.method, str(call.url)) == ("GET", SERVICE_URL + asked)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        who.user_id,
        who.user_id,
        True,
        [],
    )
    assert (answer.status_code, answer.json()) == (200, document)


async def test_the_list_forwards_every_filter_and_cursor(world: World) -> None:
    """Break: one filter dropped or renamed before the service sees it."""
    world.answer = lambda _request: httpx.Response(200, json=LIST_DOCUMENT)
    filters = {
        "before": TASK,
        "limit": "25",
        "q": "ticket triage",
        "project": "example/notes",
        "workflow": "shop",
        "status": "held",
        "published": "with_pr",
        "files": "available",
    }
    answer = await world.get(OWNER, LIBRARY, params=filters)

    (call,) = world.calls
    assert call.url.path == "/v1/eval-library"
    assert dict(call.url.params) == filters
    assert (answer.status_code, answer.json()) == (200, LIST_DOCUMENT)


@pytest.mark.parametrize(
    ("path", "params", "task_id"),
    [
        (LIBRARY, {"before": "x"}, None),
        (LIBRARY, {"before": ""}, None),
        (LIBRARY, {"before": TASK.upper()}, None),
        (LIBRARY, {"before": "a\x00b"}, None),
        (f"{LIBRARY}/x", {}, "x"),
        (f"{LIBRARY}/Eval-1", {}, "Eval-1"),
        (f"{LIBRARY}/{TASK.upper()}", {}, TASK.upper()),
    ],
    ids=[
        "cursor-short",
        "cursor-empty",
        "cursor-upper",
        "cursor-nul",
        "id-short",
        "id-eval",
        "id-upper",
    ],
)
async def test_an_invalid_cursor_or_task_id_reads_as_not_found_without_a_call(
    world: World, path: str, params: dict[str, str], task_id: str | None
) -> None:
    """Break: a malformed UUID reaches the service or answers a different 4xx."""
    answer = await world.get(OWNER, path, params=params)
    assert (answer.status_code, answer.content) == NOT_FOUND
    assert world.calls == []


@pytest.mark.parametrize(
    ("params", "why"),
    [
        ({"limit": "0"}, "limit below one"),
        ({"limit": "501"}, "limit above the service's max"),
        ({"limit": "x"}, "non-integer limit"),
        ({"status": "bad"}, "unknown task status"),
        ({"published": "bad"}, "unknown publication filter"),
        ({"files": "bad"}, "unknown file filter"),
        ({"q": "a\x00b"}, "NUL in search"),
        ({"q": ""}, "empty search"),
        ({"project": ""}, "empty project"),
        ({"workflow": "a\x00b"}, "NUL in workflow"),
    ],
)
async def test_invalid_filters_are_refused_without_asking_the_service(
    world: World, params: dict[str, str], why: str
) -> None:
    """Break: an unreadable filter forwarded, or refused by the service instead."""
    answer = await world.get(OWNER, LIBRARY, params=params)
    assert (answer.status_code, world.calls) == (422, [])


async def test_a_service_not_found_reads_as_eval_not_found(world: World) -> None:
    """Break: the service's missing row read as an outage or a different address."""
    world.answer = lambda _request: httpx.Response(404, json={"error": "not_found"})
    answer = await world.get(OWNER, ONE)
    assert (answer.status_code, answer.json()) == (404, {"detail": "Eval not found"})
    assert len(world.calls) == 1


@pytest.mark.parametrize(
    "answer",
    [lambda _request: httpx.Response(500), lambda _request: httpx.Response(503)],
    ids=["error", "unavailable"],
)
async def test_a_library_read_without_an_answer_is_unavailable(
    world: World, answer: object
) -> None:
    """Break: a failed upstream read surfaced as an empty library."""
    world.answer = answer
    got = await world.get(OWNER, LIBRARY)
    assert (got.status_code, got.json()) == (503, {"detail": UNAVAILABLE})


async def test_without_a_service_address_there_is_no_library_route(
    world: World,
) -> None:
    """Break: a library route added outside the router that asks for the address."""
    world.settings["refinement_service_url"] = ""
    answers = [await world.get(OWNER, LIBRARY), await world.get(OWNER, ONE)]
    assert [one.status_code for one in answers] == [404, 404]
    assert world.calls == []
