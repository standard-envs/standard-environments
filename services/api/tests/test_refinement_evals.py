"""Whose evals the app asks the refinement service for, and who hears of a cancel."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from test_refinement_presses import Presses, _refuse_connection, world
from test_refinement_routes import (
    OWNER,
    SERVICE_URL,
    SHAREE,
    STRANGER,
    UNAVAILABLE,
    WORKFLOW,
    _claim,
)

from ge_api.services import refinement_service
from ge_core.ports.identity import Principal

__all__ = ["world"]

EVAL = "eval-0123456789ab"
LIST = "/refinement/evals"
ONE = f"{LIST}/{EVAL}"
CANCEL = f"{ONE}/cancel"
MISSING = f"{LIST}/eval-ffffffffffff"
NOT_FOUND = (404, b'{"detail":"Eval not found"}')
DOCUMENT = {"format": 1, "evals": [{"id": EVAL}], "tasks": [], "gates": []}
TOLD = [f"notify refinement_evals:{OWNER.user_id}", "commit"]


def _owners_service(request: httpx.Request) -> httpx.Response:
    """The service as it answers: the owner's one eval, and not_found for any other."""
    claimed = _claim(request)["owner"] == OWNER.user_id
    if claimed and request.url.path in (
        f"/v1/evals/{EVAL}",
        f"/v1/evals/{EVAL}/cancel",
    ):
        return httpx.Response(200, json=DOCUMENT)
    return httpx.Response(404, json={"error": "not_found"})


@pytest.mark.parametrize(
    ("path", "asked"),
    [(LIST, "/v1/evals"), (ONE, f"/v1/evals/{EVAL}")],
    ids=["list", "one"],
)
async def test_a_read_claims_the_caller_as_owner_and_no_workflow(
    world: Presses, path: str, asked: str
) -> None:
    """Break: an owner or a workflow taken from anywhere but the caller."""
    world.answer = lambda _request: httpx.Response(200, json=DOCUMENT)
    forged = {"owner": OWNER.user_id, "workflows": str(WORKFLOW)}
    answer = await world.get(SHAREE, path, params=forged)

    (call,) = world.calls
    claim = _claim(call)
    assert (call.method, str(call.url)) == ("GET", SERVICE_URL + asked)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        SHAREE.user_id,
        SHAREE.user_id,
        True,
        [],
    )
    assert (answer.status_code, answer.json()) == (200, DOCUMENT)


async def test_the_next_page_is_asked_for_by_the_last_eval(world: Presses) -> None:
    """Break: the cursor dropped, so "Show more" gives the first page again."""
    await world.get(OWNER, LIST, params={"before": EVAL})
    assert str(world.calls[0].url) == f"{SERVICE_URL}/v1/evals?before={EVAL}"


@pytest.mark.parametrize(
    ("who", "path", "sent"),
    [
        (SHAREE, ONE, {}),
        (STRANGER, ONE, {"Authorization": "Bearer se_theirs.key"}),
        (OWNER, MISSING, {}),
    ],
    ids=["a viewer of the workflow", "another account's key", "no such eval"],
)
async def test_anyone_but_the_owner_reads_the_answer_for_no_eval(
    world: Presses, who: Principal, path: str, sent: dict[str, str]
) -> None:
    """Break: one of these told apart from an eval that isn't there, or let in."""
    world.answer = _owners_service
    answer = await world.get(who, path, headers=sent)
    assert (answer.status_code, answer.content) == NOT_FOUND


@pytest.mark.parametrize(
    ("who", "path"),
    [(SHAREE, CANCEL), (OWNER, f"{MISSING}/cancel")],
    ids=["a viewer of the workflow", "no such eval"],
)
async def test_anyone_but_the_owner_cancels_nothing(
    world: Presses, who: Principal, path: str
) -> None:
    """Break: another's cancel answered some other way, or their pages told of one."""
    world.answer = _owners_service
    answer = await world.press(who, path, None)
    assert (answer.status_code, answer.content) == NOT_FOUND
    assert world.store.log == ["call"]


@pytest.mark.parametrize("eval_id", ["Eval-1", "%2e%2e", "a%3Fb", ".hidden"])
async def test_an_id_no_eval_has_builds_no_address(
    world: Presses, eval_id: str
) -> None:
    """Break: the browser's text put into the service's address."""
    read = await world.get(OWNER, f"{LIST}/{eval_id}")
    pressed = await world.press(OWNER, f"{LIST}/{eval_id}/cancel", None)
    assert (read.status_code, pressed.status_code, world.calls) == (404, 404, [])


async def test_the_owners_cancel_is_sent_once_and_their_pages_hear_of_it(
    world: Presses,
) -> None:
    """Break: a cancel sent elsewhere or twice, or an open page left saying Running."""
    world.answer = _owners_service
    answer = await world.press(OWNER, CANCEL, None)

    (call,) = world.calls
    claim = _claim(call)
    assert (call.method, str(call.url), call.content) == (
        "POST",
        f"{SERVICE_URL}/v1/evals/{EVAL}/cancel",
        b"",
    )
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [],
    )
    assert (answer.status_code, answer.json()) == (200, DOCUMENT)
    assert world.store.log == ["call", *TOLD]


async def test_a_cancel_the_service_names_a_change_for_is_told_once(
    world: Presses,
) -> None:
    """Break: a second notice from the route after the answer's own, so open pages
    read twice for one press."""
    named = {"X-Refinement-Changed": str(WORKFLOW)}
    world.answer = lambda _request: httpx.Response(200, json=DOCUMENT, headers=named)
    answer = await world.press(OWNER, CANCEL, None)
    assert answer.status_code == 200
    assert world.store.log == ["call", *TOLD]


async def test_a_refused_cancel_says_why_and_tells_nobody(world: Presses) -> None:
    """Break: an eval that already ended read as an outage."""
    said = {"error": "finished", "summary": "this eval has ended"}
    world.answer = lambda _request: httpx.Response(409, json=said)
    answer = await world.press(OWNER, CANCEL, None)
    assert (answer.status_code, answer.json()) == (
        409,
        {"detail": "this eval has ended"},
    )
    assert world.store.log == ["call"]


@pytest.mark.parametrize(
    "answer",
    [lambda _request: httpx.Response(500), _refuse_connection],
    ids=["an error", "no connection"],
)
async def test_a_cancel_without_an_answer_tells_the_pages_to_read_again(
    world: Presses, answer: Any
) -> None:
    """Break: a cancel that may have been done leaves open pages on the old state."""
    world.answer = answer
    got = await world.press(OWNER, CANCEL, None)
    assert (got.status_code, got.json()) == (503, {"detail": UNAVAILABLE})
    assert world.store.log == ["call", *TOLD]


async def test_a_cancel_is_given_up_on_as_a_press_that_starts_nothing(
    world: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Break: the call's limit taken off a press that starts no machine."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    async def slow(_request: httpx.Request) -> httpx.Response:
        """A service that answers only after the app's limit."""
        await asyncio.sleep(0.2)
        return httpx.Response(200, json=DOCUMENT)

    world.answer = slow
    answer = await world.press(OWNER, CANCEL, None)
    assert answer.status_code == 503


async def test_without_a_service_address_there_is_no_eval_route(
    world: Presses,
) -> None:
    """Break: an eval route added outside the router that asks for the address."""
    world.settings["refinement_service_url"] = ""
    answers = [
        await world.get(OWNER, LIST),
        await world.get(OWNER, ONE),
        await world.press(OWNER, CANCEL, None),
    ]
    assert [a.status_code for a in answers] == [404, 404, 404]
    assert world.calls == []
