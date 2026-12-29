"""Whose evals the app asks the refinement service for, what is sent for a task, and who
hears of a press."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from credential_vault_support import stored_key
from selected_reads_support import selected_rows
from sqlalchemy.dialects import postgresql
from test_refinement_credentials import AGENTS
from test_refinement_credentials import Store as ChoiceStore
from test_refinement_presses import ROUND, Presses, _refuse_connection, world
from test_refinement_routes import (
    ADMINS_WORKFLOW,
    OWNER,
    SERVICE_URL,
    SHAREE,
    STRANGER,
    UNAVAILABLE,
    WORKFLOW,
    _claim,
    _workflow,
)

from ge_api.db.tables import TraceFolderShare, UserCredential
from ge_api.services import (
    credentials,
    refinement_claim,
    refinement_credentials,
    refinement_service,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal

__all__ = ["world"]

NOW = datetime.now(UTC)
EVAL = "eval-0123456789ab"
SOURCE_EVAL = "eval-0123456789abcdef"
SOURCE_TASK = "cd14d2fa-f954-5a59-9c54-2d8aba279e27"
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
        f"/v1/evals/{EVAL}/map",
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


@pytest.mark.parametrize("source", [SOURCE_TASK, SOURCE_EVAL])
async def test_variation_reads_the_callers_saved_settings(
    world: Presses, source: str
) -> None:
    """Both kinds of source use the caller's own library without a workflow claim."""
    document = {
        "format": 1,
        "seed": {
            "variation_of": source,
            "eval": SOURCE_EVAL,
            "workflow": str(WORKFLOW),
            "round": ROUND,
            "commit": "abc1234",
            "folder": "skills/deploy",
            "use_refinement_rubric": False,
            "repair_rounds": 0,
            "mcps": ["notes"],
        },
    }
    world.answer = lambda _request: httpx.Response(200, json=document)
    path = f"/refinement/eval-library/{source}/variation"
    answer = await world.get(OWNER, path, params={"owner": STRANGER.user_id})
    assert (answer.status_code, answer.json()) == (200, document)
    (call,) = world.calls
    assert (call.method, str(call.url)) == (
        "GET",
        f"{SERVICE_URL}/v1/eval-library/{source}/variation",
    )
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        [],
    )

    world.answer = _owners_service
    other = await world.get(SHAREE, path, params={"owner": OWNER.user_id})
    assert (other.status_code, other.content) == NOT_FOUND
    assert _claim(world.calls[-1])["owner"] == SHAREE.user_id

    world.answer = lambda _request: httpx.Response(404, json={"detail": "Not Found"})
    older = await world.get(OWNER, path)
    assert (older.status_code, older.json()) == (503, {"detail": UNAVAILABLE})


@pytest.mark.parametrize(
    "source", [EVAL, SOURCE_EVAL.upper(), SOURCE_TASK.upper(), "eval-0123456789abcdeg"]
)
async def test_malformed_variation_stays_in_the_app(
    world: Presses, source: str
) -> None:
    """An invalid eval or library ID reads as missing without a service call."""
    answer = await world.get(OWNER, f"/refinement/eval-library/{source}/variation")
    assert (answer.status_code, answer.content) == NOT_FOUND
    assert world.calls == []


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
        (SHAREE, f"{ONE}/map", {}),
    ],
    ids=[
        "a viewer of the workflow",
        "another account's key",
        "no such eval",
        "a viewer's read of the map",
    ],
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


TASK = "5f0e4a52-7c0a-5d52-9b7e-0c3a4f3f1a10"
FILES = f"{ONE}/tasks/{TASK}/files"
TARGET = f"{ONE}/target"
DECIDE = f"{ONE}/tasks/{TASK}/decision"
ACCEPT = {"action": "accept", "repository": "example-org/notes"}
SETUP = {"action": "setup", "repository": "example-org/notes"}
GONE = (404, {"error": "file_gone"}, "This file is no longer kept.")
LOST = (404, {"error": "not_found"}, "Eval not found")


@pytest.mark.parametrize(("status", "said", "read"), [GONE, LOST], ids=["gone", "none"])
async def test_a_file_is_asked_for_by_its_exact_path(
    world: Presses, status: int, said: dict[str, str], read: str
) -> None:
    """Break: a name cut at its "&" or "#", or a lost file read as a lost eval."""
    world.answer = lambda _request: httpx.Response(status, json=said)
    name = "tests/a & b #1.py"
    answer = await world.get(OWNER, FILES, params={"path": name})

    (call,) = world.calls
    assert call.url.path == f"/v1/evals/{EVAL}/tasks/{TASK}/files"
    assert dict(call.url.params) == {"path": name}
    assert (answer.status_code, answer.json()) == (status, {"detail": read})


async def test_the_target_claims_the_callers_own_workflows_a_claim_at_a_time(
    world: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Break: a workflow shared to the caller named as theirs, or an eval out of reach
    because its workflow is past the first claim."""
    monkeypatch.setattr(refinement_claim, "WORKFLOWS_PER_CLAIM", 2)
    world.store.rows += [_workflow(UUID(int=n), OWNER.user_id) for n in (10, 11)]
    world.store.rows.append(
        TraceFolderShare(folder_id=ADMINS_WORKFLOW, user_id=OWNER.user_id)
    )
    found = {
        "repository": "example-org/notes",
        "repository_id": 47,
        "visibility": "private",
    }
    replies = [
        httpx.Response(404, json={"error": "not_found"}),
        httpx.Response(200, json=found),
    ]
    world.answer = lambda _request: replies.pop(0)
    answer = await world.get(OWNER, TARGET)

    claimed = [_claim(call)["workflows"] for call in world.calls]
    assert [len(part) for part in claimed] == [2, 1]
    assert sorted(claimed[0] + claimed[1]) == sorted(
        str(one) for one in (WORKFLOW, UUID(int=10), UUID(int=11))
    )
    assert (answer.status_code, answer.json()) == (200, found)


async def test_a_repository_that_cannot_be_reached_says_why(world: Presses) -> None:
    """Break: a repository the app no longer reaches read as an outage."""
    said = {"error": "repository", "summary": "The linked repository can't be reached."}
    world.answer = lambda _request: httpx.Response(409, json=said)
    answer = await world.get(OWNER, TARGET)
    assert (answer.status_code, answer.json()) == (409, {"detail": said["summary"]})


async def test_no_other_read_passes_a_409_on(world: Presses) -> None:
    """Break: every page's read answering 409 where it said refinement was out."""
    said = {"error": "repository", "summary": "made up"}
    world.answer = lambda _request: httpx.Response(409, json=said)
    answer = await world.get(OWNER, TARGET.replace("target", "reasons"))
    assert answer.status_code == 503


@pytest.mark.parametrize(
    "sent",
    [
        ACCEPT,
        ACCEPT | {"repository_id": 47},
        SETUP,
        SETUP | {"repository_id": 47},
        {"action": "drop"},
    ],
    ids=["accept-legacy", "accept-with-id", "setup-legacy", "setup-with-id", "drop"],
)
async def test_a_decision_goes_as_confirmed_and_the_owners_pages_hear_of_it(
    world: Presses, sent: dict[str, str | int]
) -> None:
    """Break: a repository other than the confirmed one sent, or a page left unread."""
    world.answer = lambda _request: httpx.Response(200, json=DOCUMENT)
    answer = await world.press(OWNER, DECIDE, sent)

    (call,) = world.calls
    claim = _claim(call)
    assert (call.method, call.url.path) == (
        "POST",
        f"/v1/evals/{EVAL}/tasks/{TASK}/decision",
    )
    assert json.loads(call.content) == sent
    assert (claim["sub"], claim["owner"], claim["may_act"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
    )
    assert (answer.status_code, answer.json()) == (200, DOCUMENT)
    assert world.store.log == ["call", *TOLD]


@pytest.mark.parametrize("action", ["accept", "setup"])
@pytest.mark.parametrize("value", [True, "47", 0, -1])
async def test_a_nonpositive_or_noninteger_repository_id_is_not_forwarded(
    world: Presses, action: str, value: bool | str | int
) -> None:
    """Invalid GitHub IDs do not reach the hosted decision service."""
    answer = await world.press(
        OWNER, DECIDE, {**ACCEPT, "action": action, "repository_id": value}
    )
    assert (answer.status_code, world.calls) == (422, [])


@pytest.mark.parametrize(
    ("code", "summary"),
    [
        ("files_lost", "The eval's files are no longer kept."),
        ("still_running", "The eval has yet to end and save its files."),
        ("not_offered", "This setup draft already has a pull request."),
    ],
)
async def test_a_refused_setup_decision_passes_the_reason_and_tells_nobody(
    world: Presses, code: str, summary: str
) -> None:
    """Refused setup decisions surface the service sentence without notifying."""
    world.answer = lambda _request: httpx.Response(
        409, json={"error": code, "summary": summary}
    )
    answer = await world.press(OWNER, DECIDE, SETUP | {"repository_id": 47})
    assert (answer.status_code, answer.json()) == (409, {"detail": summary})
    assert world.store.log == ["call"]


@pytest.mark.parametrize(
    ("action", "status"),
    [("accept", 200), ("take", 200), ("setup", 200), ("drop", 503)],
)
async def test_only_a_decision_that_starts_a_machine_is_waited_for(
    world: Presses, monkeypatch: pytest.MonkeyPatch, action: str, status: int
) -> None:
    """Break: an Accept called failed while its machine is being asked for."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    async def slow(_request: httpx.Request) -> httpx.Response:
        """A service that answers only after the app's limit."""
        await asyncio.sleep(0.2)
        return httpx.Response(200, json=DOCUMENT)

    world.answer = slow
    answer = await world.press(OWNER, DECIDE, {**ACCEPT, "action": action})
    assert answer.status_code == status


FORM = f"/refinement/workflows/{WORKFLOW}/rounds/{ROUND}/eval-form"
START = f"/refinement/workflows/{WORKFLOW}/rounds/{ROUND}/evals"
FORM_ID = UUID(int=99)
SIGN_IN = CredentialKind.OAUTH_SUBSCRIPTION


class Stored(ChoiceStore):
    """The store of sign-ins and choices, which also answers a read's access query."""

    async def execute(self, statement: Any) -> Any:
        """Rows are read as they are stored; a write or a notice is the store's own."""
        if statement.is_dml or "pg_notify" in str(
            statement.compile(dialect=postgresql.dialect())
        ):
            return await super().execute(statement)
        return selected_rows(statement, self.rows, now=NOW)


@pytest.fixture
def form(world: Presses, monkeypatch: pytest.MonkeyPatch) -> Presses:
    """The same app over a store that also keeps sign-ins and choices of them."""
    monkeypatch.setattr(credentials, "native_agent_definitions", lambda: AGENTS)
    world.store = Stored()
    world.answer = lambda _request: httpx.Response(200, json=DOCUMENT)
    return world


def _save(
    form: Presses,
    provider: CredentialProvider = CredentialProvider.OPENAI,
    **row: Any,
) -> UserCredential:
    """A saved sign-in, the owner's unless told otherwise."""
    saved = stored_key(provider, SIGN_IN, secret_ref="made-up", **row)
    form.store.rows.append(saved)
    return saved


def _role(cli: str, picked: UserCredential | UUID | None = None) -> dict[str, Any]:
    """One role as the form sends it."""
    chosen = getattr(picked, "credential_id", picked)
    role = {"cli": cli, "model": "a-model"}
    return role | ({"credential_id": str(chosen)} if chosen else {})


def _sent(**roles: dict[str, Any]) -> dict[str, Any]:
    """The form as the page sends it."""
    return {
        "id": str(FORM_ID),
        "commit": "abc1234",
        "folder": "skills/deploy",
        "roles": roles,
        "use_refinement_rubric": False,
        "values": {"scenarios": "a rollback", "max_tasks": 3, "lint": True},
    }


def _kept(form: Presses) -> list[tuple[Any, ...]]:
    """Each stored choice."""
    return sorted(
        (c.workflow_id, c.eval_id, c.lane, c.role, c.cli, c.credential_id)
        for c in form.store.choices()
    )


async def test_a_start_keeps_each_pick_under_the_form_and_sends_none_of_them(
    form: Presses,
) -> None:
    """Break: a pick lost, saved for the whole workflow or under a CLI name no job asks
    by, or its id sent to the service."""
    builds = _save(form)
    judges = _save(form, CredentialProvider.ANTIGRAVITY)
    roles = {"builder": _role("codex", builds), "judge": _role("agy", judges)}
    answer = await form.press(OWNER, START, _sent(**roles, solver=_role("codex")))

    assert (answer.status_code, answer.json()) == (200, DOCUMENT), answer.text
    assert _kept(form) == [
        (WORKFLOW, FORM_ID, "", "builder", "codex", builds.credential_id),
        (WORKFLOW, FORM_ID, "", "judge", "antigravity-cli", judges.credential_id),
    ]
    (call,) = form.calls
    claim = _claim(call)
    assert (call.method, str(call.url)) == ("POST", f"{SERVICE_URL}/v1/evals")
    assert (claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        True,
        [str(WORKFLOW)],
    )
    assert json.loads(call.content) == {
        "id": str(FORM_ID),
        "round": ROUND,
        "commit": "abc1234",
        "folder": "skills/deploy",
        "use_refinement_rubric": False,
        "scenarios": "a rollback",
        "max_tasks": 3,
        "lint": True,
        "roles": {
            "builder": {"cli": "codex", "model": "a-model", "effort": ""},
            "judge": {"cli": "agy", "model": "a-model", "effort": ""},
            "solver": {"cli": "codex", "model": "a-model", "effort": ""},
        },
    }
    # The choices are stored before the service can ask for access on them.
    assert form.store.log == [
        "commit",
        "call",
        f"notify refinement_evals:{OWNER.user_id}",
        "commit",
    ]


async def test_plain_start_ignores_a_nested_variation_parent(form: Presses) -> None:
    """A named field inside values cannot turn a plain start into a variation."""
    sent = _sent(builder=_role("codex"))
    sent["values"]["variation_of"] = SOURCE_EVAL
    answer = await form.press(OWNER, START, sent)
    assert answer.status_code == 200, answer.text
    (call,) = form.calls
    assert "variation_of" not in json.loads(call.content)


@pytest.mark.parametrize("source", [SOURCE_TASK, SOURCE_EVAL])
async def test_variation_starts_with_the_chosen_parent(
    form: Presses, source: str
) -> None:
    """The start sends the parent, form ID and round under the workflow claim."""
    sent = _sent(builder=_role("codex")) | {"variation_of": source}
    answer = await form.press(OWNER, START, sent)
    assert answer.status_code == 200, answer.text
    (call,) = form.calls
    body = json.loads(call.content)
    assert (body["variation_of"], body["id"], body["round"]) == (
        source,
        str(FORM_ID),
        ROUND,
    )
    assert _claim(call)["workflows"] == [str(WORKFLOW)]


async def test_team_map_keeps_the_round_commit_and_selected_starting_state(
    form: Presses,
) -> None:
    """Forward the saved state alongside the refinement that the owner chose."""
    sent = _sent(builder=_role("codex")) | {
        "folder": "plugins/shop",
        "map_only": True,
        "values": {"type": "mac"},
        "state_pack": "opening",
        "base": "rex-agent-teams",
    }
    answer = await form.press(OWNER, START, sent)
    assert answer.status_code == 200, answer.text
    (call,) = form.calls
    body = json.loads(call.content)
    assert (body["round"], body["commit"], body["folder"]) == (
        ROUND,
        "abc1234",
        "plugins/shop",
    )
    assert (body["state_pack"], body["base"]) == ("opening", "rex-agent-teams")


async def test_a_team_s_start_asks_to_map_it_with_the_builder_alone(
    form: Presses,
) -> None:
    """Break: the app refuses or drops `map_only`, so no team's eval can start."""
    sent = _sent(builder=_role("codex")) | {"map_only": True, "values": {"type": "mac"}}

    answer = await form.press(OWNER, START, sent)

    assert answer.status_code == 200, answer.text
    body = json.loads(form.calls[0].content)
    assert (body["map_only"], body["type"], list(body["roles"])) == (
        True,
        "mac",
        ["builder"],
    )


def _build_roles(form: Presses) -> dict[str, UserCredential]:
    """A saved sign-in for each role of a team build, on a CLI the role can take."""
    return {
        "builder": _save(form),
        "solver": _save(form, label="solver"),
        "judge": _save(form, CredentialProvider.ANTIGRAVITY),
        "review": _save(form, label="review"),
    }


async def test_a_team_s_build_says_so_and_keeps_the_pick_of_each_role(
    form: Presses,
) -> None:
    """Break: `map_only: false` dropped, which the service refuses, or a role's pick."""
    saved = _build_roles(form)
    roles = {
        name: _role("agy" if name == "judge" else "codex", pick)
        for name, pick in saved.items()
    }
    sent = _sent(**roles) | {"map_only": False, "values": {"type": "mac"}}

    answer = await form.press(OWNER, START, sent)

    assert answer.status_code == 200, answer.text
    body = json.loads(form.calls[0].content)
    assert (body.get("map_only"), set(body["roles"])) == (False, set(saved))
    assert "team_smoke" not in body
    assert {(role, pick) for *_, role, _cli, pick in _kept(form)} == {
        (name, pick.credential_id) for name, pick in saved.items()
    }


@pytest.mark.parametrize("extra", [{}, {"map_only": None}], ids=["left out", "null"])
async def test_a_start_that_does_not_choose_sends_no_choice(
    form: Presses, extra: dict[str, None]
) -> None:
    """Break: an older page's team start is read as a build that nobody asked for."""
    sent = _sent(builder=_role("codex")) | {"values": {"type": "mac"}} | extra
    answer = await form.press(OWNER, START, sent)
    assert answer.status_code == 200, answer.text
    assert "map_only" not in json.loads(form.calls[0].content)


@pytest.mark.parametrize("role", ["builder", "solver", "judge", "review"])
async def test_a_team_s_build_starts_nothing_on_a_pick_that_cannot_run_a_role(
    form: Presses, role: str
) -> None:
    """Break: a role of a build whose pick is not checked, or the others' picks kept."""
    saved: dict[str, Any] = {**_build_roles(form), role: uuid4()}
    roles = {
        name: _role("agy" if name == "judge" else "codex", pick)
        for name, pick in saved.items()
    }
    answer = await form.press(OWNER, START, _sent(**roles) | {"map_only": False})
    assert answer.status_code == 409, answer.text
    assert answer.json()["detail"].startswith(f"{role}: ")
    assert (form.calls, _kept(form)) == ([], [])


@pytest.mark.parametrize(("status", "answered"), [(409, 409), (422, 422), (500, 503)])
async def test_a_start_keeps_its_pick_whatever_the_service_answers(
    form: Presses, status: int, answered: int
) -> None:
    """Break: a pick taken back after the answer, when an eval may be there."""
    form.answer = lambda _request: httpx.Response(
        status, json={"error": "commit_changed", "summary": "The commit changed."}
    )
    builds = _save(form)
    answer = await form.press(OWNER, START, _sent(builder=_role("codex", builds)))
    assert (answer.status_code, len(_kept(form))) == (answered, 1), answer.text


async def test_a_start_is_waited_for_while_its_machine_is_asked_for(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Break: a start that worked called failed at the app's usual limit."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    async def slow(_request: httpx.Request) -> httpx.Response:
        """A service that answers only after that limit."""
        await asyncio.sleep(0.2)
        return httpx.Response(200, json=DOCUMENT)

    form.answer = slow
    answer = await form.press(OWNER, START, _sent(builder=_role("codex")))
    assert answer.status_code == 200, answer.text


async def test_a_refused_start_takes_back_no_pick_of_a_later_one(
    form: Presses,
) -> None:
    """Break: a start refused after a later one of the same form was taken drops that
    one's pick, so its job runs on another sign-in."""
    builds = _save(form)
    sent = _sent(builder=_role("codex", builds))

    async def refused_after_another(_request: httpx.Request) -> httpx.Response:
        """Take a later press of the same form, then refuse this one."""
        form.answer = lambda _later: httpx.Response(200, json=DOCUMENT)
        later = await form.press(OWNER, START, sent)
        assert later.status_code == 200, later.text
        return httpx.Response(422, json={"summary": "No."})

    form.answer = refused_after_another
    answer = await form.press(OWNER, START, sent)

    assert (answer.status_code, len(_kept(form))) == (422, 1), answer.text


async def test_a_refusal_after_a_lost_answer_keeps_the_picks(form: Presses) -> None:
    """Break: a resend the service refuses takes the picks of the eval already made."""
    builds = _save(form)
    sent = _sent(builder=_role("codex", builds))
    form.answer = lambda _request: httpx.Response(500)
    await form.press(OWNER, START, sent)
    form.answer = lambda _request: httpx.Response(422, json={"summary": "No."})
    answer = await form.press(OWNER, START, sent)
    assert (answer.status_code, len(_kept(form))) == (422, 1), answer.text


async def test_a_pick_sent_again_without_one_goes_back_to_what_was_saved(
    form: Presses,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clearing an eval override needs no list of gateway keys."""
    form.services.settings.cheaperinference_byok_enabled = True
    builds = _save(form)
    await form.press(OWNER, START, _sent(builder=_role("codex", builds)))
    assert len(_kept(form)) == 1

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        """The owner need not load saved keys to clear a choice."""
        raise AssertionError("Default roles should not list gateway keys")

    monkeypatch.setattr(refinement_credentials, "list_credentials", unavailable)
    answer = await form.press(OWNER, START, _sent(builder=_role("codex")))
    assert answer.status_code == 200
    assert _kept(form) == []


@pytest.mark.parametrize(
    "picked",
    [
        lambda form: _save(form, user_id=STRANGER.user_id),
        lambda form: _save(form, revoked_at=NOW),
        lambda form: _save(form, CredentialProvider.ANTHROPIC),
        lambda _form: uuid4(),
    ],
    ids=["another account's", "removed", "another CLI's", "no such one"],
)
async def test_a_pick_that_cannot_run_the_role_starts_nothing(
    form: Presses, picked: Any
) -> None:
    """Break: an eval started on a sign-in that is not the caller's to spend."""
    good = _save(form, label="good")
    roles = {"builder": _role("codex", good), "solver": _role("codex", picked(form))}
    answer = await form.press(OWNER, START, _sent(**roles))
    assert answer.status_code == 409, answer.text
    assert answer.json()["detail"] == (
        "solver: this is not one of your saved sign-ins or keys that can run this CLI"
    )
    assert (form.calls, _kept(form)) == ([], [])


@pytest.mark.parametrize("who", [SHAREE, STRANGER], ids=["sharee", "stranger"])
async def test_only_the_owner_reads_the_form_or_starts_an_eval(
    form: Presses, who: Principal
) -> None:
    """Break: someone the workflow is shared with spending on it, or seeing its form."""
    read = await form.get(who, FORM)
    started = await form.press(who, START, _sent(builder=_role("codex")))
    hidden = (404, {"detail": "Workflow not found"})
    assert (read.status_code, read.json()) == hidden
    assert (started.status_code, started.json()) == hidden
    assert (form.calls, _kept(form)) == ([], [])


async def test_the_form_is_the_service_s_for_that_plan(form: Presses) -> None:
    """Break: the form asked for at another plan's address, or its answer changed."""
    form.answer = lambda _request: httpx.Response(200, json={"format": 1, "form": {}})
    answer = await form.get(OWNER, FORM)
    assert (answer.status_code, answer.json()) == (200, {"format": 1, "form": {}})
    (call,) = form.calls
    assert str(call.url) == f"{SERVICE_URL}/v1/rounds/{ROUND}/eval-form"


async def test_starting_an_eval_on_a_deleting_lanes_round_returns_409(
    form: Presses,
) -> None:
    """Open lane removal blocks eval starts on that lane's round before saving picks."""
    from ge_api.db.tables import DataRemoval
    from ge_api.services.data_removals import LANE_DELETING

    form.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=101),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )
    form.answer = lambda _r: httpx.Response(
        200,
        json={
            "rounds": [
                {
                    "id": ROUND,
                    "workflow": str(WORKFLOW),
                    "kind": "lane",
                    "lane": "mac",
                    "sources": [],
                }
            ]
        },
    )
    good = _save(form, label="good")
    answer = await form.press(OWNER, START, _sent(builder=_role("codex", good)))
    assert (answer.status_code, answer.json(), _kept(form)) == (
        409,
        {"detail": LANE_DELETING},
        [],
    )
    assert [call.method for call in form.calls] == ["GET"]


async def test_eval_gateway_key(form: Presses) -> None:
    """A gateway key belongs to this eval, and cannot be used for an agy role."""
    key = stored_key(
        CredentialProvider.OPENROUTER, CredentialKind.API_KEY, secret_ref="made-up"
    )
    form.store.rows.append(key)
    sent = _sent(builder=_role("claude-code", key))
    form.services.settings.cheaperinference_byok_enabled = False
    assert (await form.press(OWNER, START, sent)).status_code == 409
    form.services.settings.cheaperinference_byok_enabled = True
    assert (
        await form.press(OWNER, START, _sent(judge=_role("agy", key)))
    ).status_code == 409
    assert (form.calls, _kept(form)) == ([], [])
    answer = await form.press(OWNER, START, sent)
    assert answer.status_code == 200, answer.text
    assert _kept(form) == [
        (WORKFLOW, FORM_ID, "", "builder", "claude-code", key.credential_id)
    ]
    assert "credential_id" not in json.loads(form.calls[0].content)["roles"]["builder"]


RESUME_FORM = f"{ONE}/resume-form"
RESUME = f"{ONE}/resume"
RESUME_ROLES = {
    "builder": {"cli": "codex", "model": "gpt-6-luna", "effort": "high"},
    "solver": {"cli": "codex", "model": "gpt-6-luna", "effort": "medium"},
    "judge": {"cli": "agy", "model": "gemini-3", "effort": "high"},
}


def _resume_doc(
    *,
    map_only: bool = False,
    roles: dict[str, Any] | None = None,
    refused: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A service `resume_form` document shaped like `records-v1.json`."""
    label = "Resume mapping" if map_only else "Resume map and build"
    return {
        "format": 1,
        "resume_form": {
            "parent": EVAL,
            "round": ROUND,
            "map_only": None if refused else map_only,
            "warning": None
            if refused
            else "Resuming starts a new builder call with the original settings.",
            "roles": None
            if refused
            else (roles if roles is not None else RESUME_ROLES),
            "fields": []
            if refused
            else [
                {
                    "name": "builder_timeout_minutes",
                    "type": "number",
                    "label": "Builder and review calls",
                    "help": "In minutes, for each call. Empty: no limit.",
                    "choices": None,
                    "default": 20,
                    "minimum": 1,
                },
                {
                    "name": "map_timeout_minutes",
                    "type": "number",
                    "label": "Map workflow",
                    "help": "",
                    "choices": None,
                    "default": 15,
                    "minimum": 0,
                },
            ],
            "time_limits_help": (
                "In minutes. Empty: the limit of builder and review calls. 0: no limit."
            ),
            "actions": [] if refused else [{"id": "resume", "label": label}],
            "refused": refused,
        },
    }


def _round_doc(
    *,
    workflow_id: UUID = WORKFLOW,
    kind: str = "lane",
    lane: str | None = "mac",
) -> dict[str, Any]:
    """A minimal service round document identifying workflow and lane."""
    return {
        "format": 1,
        "rounds": [
            {
                "id": ROUND,
                "workflow": str(workflow_id),
                "kind": kind,
                "lane": lane,
                "sources": [],
            }
        ],
    }


async def test_resume_form_claims_owned_workflows_and_resolves_scope(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owned claims exclude shared workflows and resolve workflow name and lane."""
    monkeypatch.setattr(refinement_claim, "WORKFLOWS_PER_CLAIM", 2)
    other = UUID(int=10)
    third = UUID(int=11)
    form.store.rows += [
        _workflow(other, OWNER.user_id),
        _workflow(third, OWNER.user_id),
        TraceFolderShare(folder_id=ADMINS_WORKFLOW, user_id=OWNER.user_id),
    ]
    wf_name = next(
        row.name
        for row in form.store.rows
        if getattr(row, "folder_id", None) == WORKFLOW
    )

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve the form and its round only to a claim naming the workflow."""
        claimed = set(_claim(request)["workflows"])
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            if str(WORKFLOW) in claimed:
                return httpx.Response(200, json=_resume_doc())
            return httpx.Response(404, json={"error": "not_found"})
        if request.url.path == f"/v1/rounds/{ROUND}":
            assert str(WORKFLOW) in claimed
            return httpx.Response(200, json=_round_doc(kind="lane", lane="mac"))
        return httpx.Response(404, json={"error": "not_found"})

    form.answer = answer
    got = await form.get(OWNER, RESUME_FORM)
    assert got.status_code == 200, got.text
    payload = got.json()
    assert payload["workflow_id"] == str(WORKFLOW)
    assert payload["workflow_name"] == wf_name
    assert payload["lane"] == "mac"
    assert payload["resume_form"]["roles"] == RESUME_ROLES
    for call in form.calls:
        assert str(ADMINS_WORKFLOW) not in _claim(call)["workflows"]


@pytest.mark.parametrize("who", [SHAREE, STRANGER], ids=["sharee", "stranger"])
async def test_resume_form_and_resume_hide_foreign_evals(
    form: Presses, who: Principal
) -> None:
    """No claim names a workflow of someone else, which the service would answer for."""

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve the eval only to a claim naming its workflow."""
        if str(WORKFLOW) not in _claim(request)["workflows"]:
            return httpx.Response(404, json={"error": "not_found"})
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            return httpx.Response(200, json=_resume_doc())
        if request.url.path == f"/v1/rounds/{ROUND}":
            return httpx.Response(200, json=_round_doc())
        return httpx.Response(200, json=DOCUMENT)

    form.answer = answer
    read = await form.get(who, RESUME_FORM)
    pressed = await form.press(who, RESUME, {"id": str(FORM_ID)})
    assert (read.status_code, read.content) == NOT_FOUND
    assert (pressed.status_code, pressed.content) == NOT_FOUND
    assert all(str(WORKFLOW) not in _claim(call)["workflows"] for call in form.calls)


async def test_resume_saves_fixed_role_picks_and_forwards_only_id_and_limits(
    form: Presses,
) -> None:
    """CLI comes from resume_form; null clears a limit and unset stays omitted."""
    builds = _save(form)
    judges = _save(form, CredentialProvider.ANTIGRAVITY)

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve a resume form, its master round and any press."""
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            return httpx.Response(200, json=_resume_doc())
        if request.url.path == f"/v1/rounds/{ROUND}":
            return httpx.Response(200, json=_round_doc(kind="master", lane=None))
        return httpx.Response(200, json=DOCUMENT)

    form.answer = answer
    got = await form.press(
        OWNER,
        RESUME,
        {
            "id": str(FORM_ID),
            "roles": {
                "builder": str(builds.credential_id),
                "judge": str(judges.credential_id),
            },
            "map_timeout_minutes": None,
        },
    )
    assert (got.status_code, got.json()) == (200, DOCUMENT), got.text
    assert _kept(form) == [
        (WORKFLOW, FORM_ID, "", "builder", "codex", builds.credential_id),
        (WORKFLOW, FORM_ID, "", "judge", "antigravity-cli", judges.credential_id),
    ]
    post_call = form.calls[-1]
    assert (post_call.method, post_call.url.path) == (
        "POST",
        f"/v1/evals/{EVAL}/resume",
    )
    assert _claim(post_call)["workflows"] == [str(WORKFLOW)]
    assert json.loads(post_call.content) == {
        "id": str(FORM_ID),
        "map_timeout_minutes": None,
    }
    assert form.store.log == [
        "commit",
        "call",
        "call",
        "commit",
        "commit",
        "call",
        f"notify refinement_evals:{OWNER.user_id}",
        "commit",
    ]


async def test_resume_rejects_unknown_role_and_extra_fields(form: Presses) -> None:
    """Unknown roles and extra fields such as team_smoke fail with 422."""
    good = _save(form)

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve a map-only resume form, its round and any press."""
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            return httpx.Response(
                200,
                json=_resume_doc(
                    map_only=True, roles={"builder": RESUME_ROLES["builder"]}
                ),
            )
        if request.url.path == f"/v1/rounds/{ROUND}":
            return httpx.Response(200, json=_round_doc())
        return httpx.Response(200, json=DOCUMENT)

    form.answer = answer
    unknown = await form.press(
        OWNER,
        RESUME,
        {"id": str(FORM_ID), "roles": {"solver": str(good.credential_id)}},
    )
    extra = await form.press(
        OWNER,
        RESUME,
        {"id": str(FORM_ID), "team_smoke": True},
    )
    assert unknown.status_code == 422
    assert extra.status_code == 422
    assert _kept(form) == []
    assert all(call.method == "GET" for call in form.calls)


@pytest.mark.parametrize(
    "round_status",
    [200, 404, 503],
    ids=["round-resolved", "round-missing", "round-unavailable"],
)
async def test_resume_replays_lost_answer_when_resume_form_is_refused(
    form: Presses, round_status: int
) -> None:
    """A refused form saves no picks and replays whatever the round read answers."""
    stale_cred = uuid4()

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve a refused resume form and the round read's document or failure."""
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            return httpx.Response(
                200,
                json=_resume_doc(
                    refused={"code": "map_changed", "summary": "Inputs changed."}
                ),
            )
        if request.url.path == f"/v1/rounds/{ROUND}":
            if round_status == 404:
                return httpx.Response(404, json={"error": "not_found"})
            if round_status == 503:
                return httpx.Response(503, json={"error": "unavailable"})
            return httpx.Response(200, json=_round_doc())
        return httpx.Response(200, json=DOCUMENT)

    form.answer = answer
    got = await form.press(
        OWNER,
        RESUME,
        {
            "id": str(FORM_ID),
            "roles": {"builder": str(stale_cred)},
            "builder_timeout_minutes": 45,
        },
    )
    assert (got.status_code, got.json()) == (200, DOCUMENT), got.text
    assert _kept(form) == []
    post_call = form.calls[-1]
    assert (post_call.method, post_call.url.path) == (
        "POST",
        f"/v1/evals/{EVAL}/resume",
    )
    assert json.loads(post_call.content) == {
        "id": str(FORM_ID),
        "builder_timeout_minutes": 45,
    }


async def test_resume_is_waited_for_while_its_machine_starts(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`resume` is marked unhurried in `_starts_work` so slow starts return 200."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    async def slow(request: httpx.Request) -> httpx.Response:
        """Serve the reads at once and the resume press late."""
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            return httpx.Response(200, json=_resume_doc())
        if request.url.path == f"/v1/rounds/{ROUND}":
            return httpx.Response(200, json=_round_doc())
        await asyncio.sleep(0.2)
        return httpx.Response(200, json=DOCUMENT)

    form.answer = slow
    got = await form.press(OWNER, RESUME, {"id": str(FORM_ID)})
    assert got.status_code == 200, got.text


async def test_resume_blocks_deleting_lane_with_409_and_hides_get_with_404(
    form: Presses,
) -> None:
    """Open lane removal hides GET resume-form (404) and blocks POST resume (409)."""
    from ge_api.db.tables import DataRemoval
    from ge_api.services.data_removals import LANE_DELETING

    form.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=102),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )

    def answer(request: httpx.Request) -> httpx.Response:
        """Serve a resume form whose round is on the lane being deleted."""
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            return httpx.Response(200, json=_resume_doc())
        if request.url.path == f"/v1/rounds/{ROUND}":
            return httpx.Response(200, json=_round_doc(kind="lane", lane="mac"))
        return httpx.Response(200, json=DOCUMENT)

    form.answer = answer
    good = _save(form)
    read = await form.get(OWNER, RESUME_FORM)
    pressed = await form.press(
        OWNER,
        RESUME,
        {"id": str(FORM_ID), "roles": {"builder": str(good.credential_id)}},
    )
    assert (read.status_code, read.content) == NOT_FOUND
    assert (pressed.status_code, pressed.json(), _kept(form)) == (
        409,
        {"detail": LANE_DELETING},
        [],
    )
