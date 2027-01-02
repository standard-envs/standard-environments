"""Whose evals the app asks the refinement service for, what is sent for a task, and who
hears of a press."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from credential_vault_support import stored_key
from fastapi import HTTPException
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

from ge_api.db.tables import (
    DataRemoval,
    RepoSource,
    TraceFolderShare,
    TraceRun,
    UserCredential,
)
from ge_api.routers import refinement
from ge_api.services import (
    credentials,
    refinement_claim,
    refinement_credentials,
    refinement_service,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role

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


async def test_a_read_that_passes_a_409_on_does_not_pass_a_422_on(
    world: Presses,
) -> None:
    """Break: what a preview passes on taken for every read that can be refused."""
    said = {"error": "bad_request", "summary": "made up"}
    world.answer = lambda _request: httpx.Response(422, json=said)
    answer = await world.get(OWNER, TARGET)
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
TEAM_CHECK = f"/refinement/workflows/{WORKFLOW}/rounds/{ROUND}/team-check"
START = f"/refinement/workflows/{WORKFLOW}/rounds/{ROUND}/evals"
FORM_ID = UUID(int=99)
SIGN_IN = CredentialKind.OAUTH_SUBSCRIPTION


class Stored(ChoiceStore):
    """The store of sign-ins and choices, which also answers a read's access query."""

    def add(self, row: Any) -> None:
        """Keep the new reservation alongside the choices."""
        self.rows.append(row)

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


async def test_eval_start_forwards_saved_eval_plan_pin_and_rejects_half_pair(
    form: Presses,
) -> None:
    """Forward eval_plan_id and eval_plan_revision together and strip forged values."""
    rev = "a" * 64
    sent = _sent(builder=_role("codex")) | {
        "eval_plan_id": "checkout-saved",
        "eval_plan_revision": rev,
        "values": {
            "eval_plan_id": "forged-plan",
            "eval_plan_revision": "b" * 64,
        },
    }
    answer = await form.press(OWNER, START, sent)
    assert answer.status_code == 200, answer.text
    (call,) = form.calls
    body = json.loads(call.content)
    assert (body["eval_plan_id"], body["eval_plan_revision"]) == (
        "checkout-saved",
        rev,
    )

    partial = _sent(builder=_role("codex")) | {"eval_plan_id": "checkout-saved"}
    refused = await form.press(OWNER, START, partial)
    assert refused.status_code == 422


async def _put_refinement(
    world: Presses,
    who: Principal,
    path: str,
    body: Any,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Issue a browser-authenticated PUT request against the refinement router."""
    from fastapi import FastAPI

    from ge_api import deps
    from ge_api.services.refinement_service import RefinementService
    from ge_api.settings import ApiSettings

    settings = ApiSettings(_env_file=None, **world.settings)
    app = FastAPI()
    app.include_router(refinement.router)
    app.state.api_settings = settings
    app.state.refinement_service = RefinementService(
        settings, httpx.MockTransport(world._service)
    )
    app.dependency_overrides[deps.get_current_user] = lambda: who
    app.dependency_overrides[deps.get_session] = lambda: world.store
    app.state.services = world.services
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.put(path, json=body, headers=headers)


async def test_owner_binds_and_clears_verified_state_pack_on_ended_run(
    world: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify pack manifest and connected repo before recording run eval inputs."""
    run_id = uuid4()
    sha = "d" * 40
    captured = "2026-12-20T10:00:00Z"
    run = TraceRun(
        run_id=run_id,
        workflow_id=WORKFLOW,
        lane="web",
        name="run-1",
        folder="2026-12-20-100000-abcdef12",
        started_at=NOW,
        last_event_at=NOW,
        ended_at=NOW,
    )
    stale_source = RepoSource(
        source_id=uuid4(),
        owner_id=OWNER.user_id,
        installation_id=10,
        github_repo_id=555,
        full_name="Acme/Shop",
        default_branch="main",
        github_user_id=99,
        created_at=NOW - timedelta(days=1),
    )
    source = RepoSource(
        source_id=uuid4(),
        owner_id=OWNER.user_id,
        installation_id=10,
        github_repo_id=777,
        full_name="Acme/Shop",
        default_branch="main",
        github_user_id=99,
        created_at=NOW,
    )
    world.store.rows.extend([run, stale_source, source])
    revision = "d" * 64
    pack_manifest = {
        "section": "state-packs",
        "id": "shop-opening",
        "revision": revision,
        "privacy": {"sanitized": True, "tier": "shared"},
        "repo": {"work_repo": "acme/shop", "base_sha": sha.upper()},
        "captured_at": captured,
    }
    world.answer = lambda req: (
        httpx.Response(200, json=pack_manifest)
        if req.url.path == "/v1/eval-artifacts/state-packs/shop-opening"
        else httpx.Response(404, json={"error": "not_found"})
    )
    path = f"/refinement/workflows/{WORKFLOW}/runs/{run_id}/eval-inputs"

    # Pre-handler 422 validation and 403 dependency failures also carry no-store.
    bad_body = await _put_refinement(world, OWNER, path, {"state_pack_id": "BAD ID"})
    assert bad_body.status_code == 422
    assert bad_body.headers["cache-control"] == "no-store"
    assert "input" not in bad_body.json()["detail"][0]

    prefix = world.services.settings.identity.api_key_prefix
    lab = Principal(user_id=OWNER.user_id, role=Role.LAB)
    forbidden = await _put_refinement(
        world,
        lab,
        path,
        {"state_pack_id": "shop-opening"},
        headers={"Authorization": f"Bearer {prefix}readonly"},
    )
    assert forbidden.status_code == 403
    assert forbidden.headers["cache-control"] == "no-store"

    # Non-owner cannot bind or probe.
    other = await _put_refinement(
        world, SHAREE, path, {"state_pack_id": "shop-opening"}
    )
    assert other.status_code == 404
    assert other.headers["cache-control"] == "no-store"

    # Owner binds verified sanitized pack; numeric repo ID comes from RepoSource.
    bound = await _put_refinement(world, OWNER, path, {"state_pack_id": "shop-opening"})
    assert bound.status_code == 200, bound.text
    assert bound.headers["cache-control"] == "no-store"
    assert bound.json()["work_repository_id"] == 777
    assert bound.json()["work_repo"] == "Acme/Shop"
    assert bound.json()["initial_checkout"] == sha
    assert bound.json()["sanitized_state_pack_id"] == "shop-opening"
    assert bound.json()["sanitized_state_pack_revision"] == revision
    assert run.eval_inputs is not None
    assert run.eval_inputs["work_repository_id"] == 777
    assert run.eval_inputs["sanitized_state_pack_revision"] == revision

    # Missing or malformed manifest revision is refused with 409.
    pack_manifest["revision"] = "not-a-sha256"
    bad_revision = await _put_refinement(
        world, OWNER, path, {"state_pack_id": "shop-opening"}
    )
    assert bad_revision.status_code == 409
    assert run.eval_inputs["sanitized_state_pack_revision"] == revision
    pack_manifest["revision"] = revision

    # Unsanitized pack is refused with 409 without overwriting existing binding.
    pack_manifest["privacy"] = {"sanitized": False, "tier": "local_only"}
    unsanitized = await _put_refinement(
        world, OWNER, path, {"state_pack_id": "shop-opening"}
    )
    assert unsanitized.status_code == 409
    assert unsanitized.headers["cache-control"] == "no-store"
    assert run.eval_inputs["sanitized_state_pack_id"] == "shop-opening"

    # Disconnected repository is refused with 409.
    pack_manifest["privacy"] = {"sanitized": True, "tier": "shared"}
    pack_manifest["repo"] = {"work_repo": "other/missing", "base_sha": sha}
    disconnected = await _put_refinement(
        world, OWNER, path, {"state_pack_id": "shop-opening"}
    )
    assert disconnected.status_code == 409

    # Null clears the binding cleanly.
    cleared = await _put_refinement(world, OWNER, path, {"state_pack_id": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["sanitized_state_pack_id"] is None
    assert cleared.json()["sanitized_state_pack_revision"] is None
    assert cleared.json()["work_repository_id"] is None
    assert run.eval_inputs is None

    # Unexpected handler failures return 500 with Cache-Control: no-store.
    async def _explode(*_args: Any, **_kwargs: Any) -> Any:
        """Simulate an unexpected persistence error inside the handler."""
        raise RuntimeError("boom")

    monkeypatch.setattr(refinement, "bind_run_eval_inputs", _explode)
    crashed = await _put_refinement(world, OWNER, path, {"state_pack_id": None})
    assert crashed.status_code == 500
    assert crashed.text == "Internal Server Error"
    assert crashed.headers["cache-control"] == "no-store"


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


async def test_team_check_reads_indexed_problems_without_saving(form: Presses) -> None:
    """Break: the draft preview loses its row diagnostics or emits an eval notice."""
    draft = {
        "commit": "abc1234",
        "team_overrides": {
            "members": [{"name": "worker", "cli": "script", "command": "", "seat": ""}]
        },
    }
    problem = {
        "field": "members.command",
        "row": 0,
        "code": "command_missing",
        "summary": "Enter a command for this script member.",
    }
    check = {
        "format": 1,
        "team_check": {
            "linked_plugins": [{"name": "shop", "source": "plugins/shop"}],
            "draft": None,
            "problems": [problem],
            "commands": [],
        },
    }
    form.answer = lambda _request: httpx.Response(200, json=check)

    answer = await form.press(OWNER, TEAM_CHECK, draft)

    assert (answer.status_code, answer.json()) == (200, check)
    (call,) = form.calls
    assert (call.method, call.url.path, json.loads(call.content)) == (
        "POST",
        f"/v1/rounds/{ROUND}/team-check",
        draft,
    )
    assert _claim(call)["workflows"] == [str(WORKFLOW)]
    assert form.store.log == ["commit", "commit", "call"]


async def test_a_team_start_keeps_the_service_s_indexed_refusal(form: Presses) -> None:
    """Break: Start drops its typed overrides or the owning row of a refusal."""
    overrides = {
        "plugins": [{"name": "shop", "source": "plugins/shop"}],
        "members": [{"name": "lead", "cli": "codex", "role": "", "may_message": ""}],
        "setup_timeout_sec": 180,
    }
    problem = {
        "field": "plugins.source",
        "row": 0,
        "code": "unlinked_plugin",
        "summary": "Choose a folder from this round's linked plugins.",
    }
    summary = "Check the team draft before starting the eval."
    form.answer = lambda _request: httpx.Response(
        422, json={"error": "team_overrides", "summary": summary, "problems": [problem]}
    )
    sent = _sent(builder=_role("codex")) | {
        "folder": "plugins/shop",
        "map_only": True,
        "values": {"type": "mac"},
        "team_overrides": overrides,
    }

    answer = await form.press(OWNER, START, sent)

    assert (answer.status_code, answer.json()) == (
        422,
        {"detail": {"summary": summary, "problems": [problem]}},
    )
    assert json.loads(form.calls[0].content)["team_overrides"] == overrides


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
    preview = await form.press(who, TEAM_CHECK, {"commit": "abc1234"})
    started = await form.press(who, START, _sent(builder=_role("codex")))
    hidden = (404, {"detail": "Workflow not found"})
    for answer in (read, preview, started):
        assert (answer.status_code, answer.json()) == hidden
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
RESUME_SCOPE = {"workflow_id": str(WORKFLOW), "workflow_name": "a", "lane": "mac"}


def _resume_doc(*, refused: bool = False) -> dict[str, Any]:
    """The service's `resume_form` for a team eval that offers or refuses to resume."""
    role = {**_role("codex"), "effort": ""}
    offer = {
        "map_only": False,
        "warning": "Resuming starts a new builder call with the original settings.",
        "roles": {
            "builder": role,
            "solver": role,
            "judge": {**role, "cli": "agy"},
        },
        "actions": [{"id": "resume", "label": "Resume map and build"}],
        "refused": None,
    }
    refusal: dict[str, Any] = {
        "map_only": None,
        "warning": None,
        "roles": None,
        "actions": [],
        "refused": {"code": "map_changed", "summary": "Inputs changed."},
    }
    return {
        "format": 1,
        "resume_form": {
            "parent": EVAL,
            "round": ROUND,
            "fields": [],
            "time_limits_help": "In minutes. 0: no limit.",
            **(refusal if refused else offer),
        },
    }


def _resume_service(
    *, refused: bool = False, round_status: int = 200, master: bool = False
) -> Callable[[httpx.Request], httpx.Response]:
    """The service for one resumable eval, found only by a claim naming its workflow."""

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer the form, its round and the press."""
        if str(WORKFLOW) not in _claim(request)["workflows"]:
            return httpx.Response(404, json={"error": "not_found"})
        if request.url.path == f"/v1/evals/{EVAL}/resume-form":
            return httpx.Response(200, json=_resume_doc(refused=refused))
        if request.url.path == f"/v1/rounds/{ROUND}" and round_status != 200:
            return httpx.Response(round_status, json={"error": "not_found"})
        if request.url.path == f"/v1/rounds/{ROUND}":
            return _retry_document(request, master=master)
        assert (request.method, request.url.path) == (
            "POST",
            f"/v1/evals/{EVAL}/resume",
        )
        return httpx.Response(200, json=DOCUMENT)

    return answer


def _paths(form: Presses) -> list[str]:
    """What the service was asked for, by the last part of each address."""
    return [call.url.path.rsplit("/", 1)[-1] for call in form.calls]


def _delete_lane(form: Presses) -> None:
    """The owner asked to delete the lane of the eval's round."""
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


async def test_resume_finds_the_owners_workflow_beyond_the_first_claim(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The form and the press both reach a workflow that a later claim names."""
    monkeypatch.setattr(refinement_claim, "WORKFLOWS_PER_CLAIM", 1)
    form.store.rows.insert(0, _workflow(UUID(int=10), OWNER.user_id))
    form.answer = _resume_service()
    read = await form.get(OWNER, RESUME_FORM)
    pressed = await form.press(OWNER, RESUME, {"id": str(FORM_ID)})
    assert read.status_code == 200, read.text
    assert read.json() == {**_resume_doc(), **RESUME_SCOPE}
    assert (pressed.status_code, pressed.json()) == (200, DOCUMENT), pressed.text
    first, own = [str(UUID(int=10))], [str(WORKFLOW)]
    claimed = [_claim(call)["workflows"] for call in form.calls]
    assert claimed == [first, own, own, first, own, own, own]


@pytest.mark.parametrize("who", [SHAREE, STRANGER], ids=["sharee", "stranger"])
async def test_resume_form_and_resume_hide_foreign_evals(
    form: Presses, who: Principal
) -> None:
    """No claim names a workflow of someone else, which the service would answer for."""
    form.answer = _resume_service()
    read = await form.get(who, RESUME_FORM)
    pressed = await form.press(who, RESUME, {"id": str(FORM_ID)})
    assert (read.status_code, read.content) == NOT_FOUND
    assert (pressed.status_code, pressed.content) == NOT_FOUND
    assert all(str(WORKFLOW) not in _claim(call)["workflows"] for call in form.calls)


async def test_resume_commits_the_picks_before_asking_for_the_child(
    form: Presses,
) -> None:
    """The CLI is the form's, and the service is sent the id and edited limits."""
    builder = _save(form)
    judge = _save(form, CredentialProvider.ANTIGRAVITY)
    limits = {"id": str(FORM_ID), "map_timeout_minutes": None}
    kept = [
        MARKER,
        (WORKFLOW, FORM_ID, "", "builder", "codex", builder.credential_id),
        (WORKFLOW, FORM_ID, "", "judge", "antigravity-cli", judge.credential_id),
    ]
    service = _resume_service()

    def answer(request: httpx.Request) -> httpx.Response:
        """Check what is stored and sent at the moment the service is asked."""
        if request.method == "POST":
            assert form.store.log[-2:] == ["commit", "call"]
            assert _kept(form) == kept
            assert json.loads(request.content) == limits
            assert _claim(request)["workflows"] == [str(WORKFLOW)]
        return service(request)

    form.answer = answer
    roles = {
        "builder": str(builder.credential_id),
        "solver": None,
        "judge": str(judge.credential_id),
    }
    got = await form.press(OWNER, RESUME, {**limits, "roles": roles})
    assert (got.status_code, got.json()) == (200, DOCUMENT), got.text
    assert form.store.log[-2:] == TOLD


@pytest.mark.parametrize("status", [404, 503])
async def test_a_refused_resume_form_survives_an_unreadable_round(
    form: Presses, status: int
) -> None:
    """The page still shows the refusal, and the saved request beside it."""
    form.answer = _resume_service(refused=True, round_status=status)
    read = await form.get(OWNER, RESUME_FORM)
    nothing = {"workflow_id": None, "workflow_name": None, "lane": None}
    assert (read.status_code, read.json()) == (
        200,
        {**_resume_doc(refused=True), **nothing},
    )
    form.answer = _resume_service(round_status=status)
    assert (await form.get(OWNER, RESUME_FORM)).status_code == status


@pytest.mark.parametrize("refused", [False, True], ids=["offered", "refused"])
@pytest.mark.parametrize("master", [False, True], ids=["lane", "master-source"])
async def test_a_lane_being_deleted_hides_resume_and_stops_a_new_one(
    form: Presses, refused: bool, master: bool
) -> None:
    """Only a refused form is passed on, where the service can but find an old child."""
    form.answer = _resume_service(refused=refused, master=master)
    lane = (await form.get(OWNER, RESUME_FORM)).json()["lane"]
    assert lane == (None if master else "mac")
    _delete_lane(form)
    hidden = await form.get(OWNER, RESUME_FORM)
    assert (hidden.status_code, hidden.content) == NOT_FOUND
    pressed = await form.press(OWNER, RESUME, {"id": str(FORM_ID)})
    assert pressed.status_code == (200 if refused else 409)
    assert _kept(form) == []


async def test_resume_with_an_unreadable_round_saves_and_sends_nothing(
    form: Presses,
) -> None:
    """Without the round the picks have no workflow to be kept under."""
    key = _save(form)
    form.answer = _resume_service(round_status=503)
    sent = {"id": str(FORM_ID), "roles": {"builder": str(key.credential_id)}}
    got = await form.press(OWNER, RESUME, sent)
    assert (got.status_code, _kept(form)) == (503, [])
    assert "resume" not in _paths(form)


async def test_a_lost_resume_is_found_again_once_the_form_refuses(
    form: Presses,
) -> None:
    """No round is read and no pick is touched, so nothing can block the replay."""
    key = _save(form)
    form.answer = _resume_service()
    sent = {"id": str(FORM_ID), "roles": {"builder": str(key.credential_id)}}
    assert (await form.press(OWNER, RESUME, sent)).status_code == 200
    before = _kept(form)
    form.store.rows.remove(key)
    form.calls.clear()
    form.answer = _resume_service(refused=True, round_status=503)
    again = await form.press(OWNER, RESUME, sent)
    assert (again.status_code, again.json()) == (200, DOCUMENT), again.text
    assert _paths(form) == ["resume-form", "resume"]
    assert json.loads(form.calls[-1].content) == {"id": str(FORM_ID)}
    assert _kept(form) == before


@pytest.mark.parametrize("picked", [False, True], ids=["defaults", "picked"])
async def test_a_resume_repeats_its_own_picks_and_takes_no_others(
    form: Presses, picked: bool
) -> None:
    """The form stays offered after a child starts, also once its key was revoked."""
    key, other = _save(form), _save(form, label="Another account")
    form.answer = _resume_service()
    roles = {"builder": str(key.credential_id)} if picked else {}
    sent = {"id": str(FORM_ID), "roles": roles}
    assert (await form.press(OWNER, RESUME, sent)).status_code == 200
    key.revoked_at = NOW
    before = _kept(form)
    assert (await form.press(OWNER, RESUME, sent)).status_code == 200
    changed = {**sent, "roles": {"builder": str(other.credential_id)}}
    assert (await form.press(OWNER, RESUME, changed)).status_code == 409
    assert _kept(form) == before
    assert _paths(form).count("resume") == 2


async def test_resume_takes_no_pick_for_a_role_the_form_does_not_have(
    form: Presses,
) -> None:
    """A mapping resume has a builder alone, and one bad role keeps no other's pick."""
    key = str(_save(form).credential_id)
    form.answer = _resume_service()
    sent = {"id": str(FORM_ID), "roles": {"builder": key, "review": key}}
    got = await form.press(OWNER, RESUME, sent)
    assert (got.status_code, _kept(form)) == (422, [])
    assert "resume" not in _paths(form)


@pytest.mark.parametrize(
    "extra",
    [
        {"team_smoke": True},
        {"roles": {"builder": "not-a-key"}},
        {"builder_timeout_minutes": 0},
        {"map_timeout_minutes": -1},
    ],
    ids=["team-smoke", "roles", "builder-below-1", "map-below-0"],
)
async def test_resume_refuses_what_it_does_not_take(
    form: Presses, extra: dict[str, Any]
) -> None:
    """Another field or a limit out of range is refused before the service is asked."""
    got = await form.press(OWNER, RESUME, {"id": str(FORM_ID), **extra})
    assert (got.status_code, form.calls) == (422, [])


async def test_resume_passes_the_services_refusal_on(form: Presses) -> None:
    """A refusal stops the press with the service's sentence."""
    service = _resume_service()
    form.answer = lambda request: (
        httpx.Response(409, json={"error": "map_changed", "summary": "Inputs changed."})
        if request.method == "POST"
        else service(request)
    )
    got = await form.press(OWNER, RESUME, {"id": str(FORM_ID)})
    assert (got.status_code, got.json()) == (409, {"detail": "Inputs changed."})
    assert _paths(form).count("resume") == 1


async def test_resume_is_waited_for_while_its_machine_starts(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`resume` is marked unhurried in `_starts_work` so slow starts return 200."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    service = _resume_service()

    async def slow(request: httpx.Request) -> httpx.Response:
        """Answer the press late."""
        if request.method == "POST":
            await asyncio.sleep(0.2)
        return service(request)

    form.answer = slow
    got = await form.press(OWNER, RESUME, {"id": str(FORM_ID)})
    assert got.status_code == 200, got.text


RETRY = f"{ONE}/retry"
RETRY_FORM = f"{RETRY}-form"


def _retry_document(request: httpx.Request, *, master: bool = False) -> httpx.Response:
    """A failed team build under one of the workflows in the owner's claim."""
    claim = _claim(request)
    if claim["owner"] != OWNER.user_id or str(WORKFLOW) not in claim["workflows"]:
        return httpx.Response(404, json={"error": "not_found"})
    if request.url.path == f"/v1/evals/{EVAL}/retry-form":
        role = {**_role("codex"), "effort": ""}
        return httpx.Response(
            200,
            json={
                "format": 1,
                "retry_form": {
                    "parent": EVAL,
                    "round": ROUND,
                    "roles": {
                        "builder": role,
                        "solver": role,
                        "judge": {**role, "cli": "claude-code"},
                    },
                    "gates": {"lint": True, "check": False, "analyze": False},
                    "refused": None,
                },
            },
        )
    if request.url.path == f"/v1/rounds/{ROUND}":
        record = {
            "id": ROUND,
            "workflow": str(WORKFLOW),
            "kind": "master" if master else "lane",
            "lane": None if master else "mac",
            "sources": [{"lane": "mac", "run": "f-nightly", "round": "run-1"}]
            if master
            else [],
        }
        return httpx.Response(200, json={"format": 1, "rounds": [record]})
    if request.url.path == f"/v1/evals/{EVAL}/retry" and request.method == "POST":
        child = {"id": "eval-00000000000000e4", "retry_of": EVAL}
        return httpx.Response(200, json={**DOCUMENT, "evals": [child]})
    return httpx.Response(404, json={"error": "not_found"})


@pytest.mark.parametrize("status", [404, 503])
async def test_unavailable_round_context_is_optional_only_when_requested(
    status: int,
) -> None:
    """Only a refused form can survive missing round context."""
    service = AsyncMock()
    service.read.side_effect = HTTPException(status)
    claim = refinement_claim.OwnedWorkflows(OWNER.user_id, (WORKFLOW,))
    assert (
        await refinement._eval_round_scope(
            ROUND, claim, OWNER, AsyncMock(), service, starting=False, optional=True
        )
        is None
    )
    with pytest.raises(HTTPException) as failure:
        await refinement._eval_round_scope(
            ROUND, claim, OWNER, AsyncMock(), service, starting=False
        )
    assert failure.value.status_code == status


MARKER = (WORKFLOW, FORM_ID, "", "", "", None)


async def test_retry_commits_the_picks_before_asking_for_the_child(
    form: Presses,
) -> None:
    """Admission may need the owner's choice as soon as the service hears the press."""
    key = _save(form)
    limits = {"id": str(FORM_ID), "repair_rounds": 0, "image_timeout_minutes": None}

    def service(request: httpx.Request) -> httpx.Response:
        """Check the reservation at dispatch and the credential-free wire body."""
        if request.method == "POST":
            assert form.store.log[-2:] == ["commit", "call"]
            assert _kept(form) == [
                MARKER,
                (WORKFLOW, FORM_ID, "", "builder", "codex", key.credential_id),
            ]
            assert json.loads(request.content) == limits
        return _retry_document(request)

    form.answer = service
    roles = {"builder": str(key.credential_id), "solver": None}
    answer = await form.press(OWNER, RETRY, {**limits, "roles": roles})
    assert answer.status_code == 200, answer.text
    assert answer.json()["evals"][0]["retry_of"] == EVAL
    assert form.store.log[-2:] == TOLD


async def test_retry_forwards_only_changed_limits_for_the_parent_workflow(
    form: Presses,
) -> None:
    """Keep the parent's scope and distinguish zero, reset and omission."""
    form.store.rows.append(_workflow(UUID(int=10), OWNER.user_id))
    form.answer = _retry_document
    sent = {"id": str(FORM_ID), "repair_rounds": 0, "image_timeout_minutes": None}
    answer = await form.press(OWNER, RETRY, sent)
    assert _kept(form) == [MARKER]
    assert answer.status_code == 200, answer.text
    assert answer.json()["evals"][0]["retry_of"] == EVAL
    (retry,) = [call for call in form.calls if call.method == "POST"]
    assert _claim(retry)["workflows"] == [str(WORKFLOW)]
    assert json.loads(retry.content) == sent
    assert form.store.log[-2:] == TOLD


async def test_retry_form_uses_owned_workflows_across_claim_batches(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Find an eval after the first claim without treating shared workflows as owned."""
    monkeypatch.setattr(refinement_claim, "WORKFLOWS_PER_CLAIM", 1)
    form.store.rows.insert(0, _workflow(UUID(int=10), OWNER.user_id))
    form.answer = _retry_document
    read = await form.get(OWNER, RETRY_FORM)
    assert read.status_code == 200
    assert [
        _claim(call)["workflows"]
        for call in form.calls
        if call.url.path.endswith("/retry-form")
    ] == [[str(UUID(int=10))], [str(WORKFLOW)]]
    assert read.json()["workflow_id"] == str(WORKFLOW)
    assert read.json()["workflow_name"] == "a"
    assert read.json()["lane"] == "mac"
    assert read.json()["retry_form"]["parent"] == EVAL
    assert read.json()["retry_form"]["roles"]["builder"]["cli"] == "codex"

    for who in (SHAREE, STRANGER):
        hidden = await form.get(who, RETRY_FORM)
        refused = await form.press(who, RETRY, {"id": str(FORM_ID)})
        assert (hidden.status_code, hidden.content) == NOT_FOUND
        assert (refused.status_code, refused.content) == NOT_FOUND
    assert all(
        str(WORKFLOW) not in _claim(call)["workflows"]
        for call in form.calls
        if _claim(call)["owner"] != OWNER.user_id
    )


@pytest.mark.parametrize(
    "change",
    [
        {"roles": {"builder": _role("agy")}},
        {"roles": {"review": None}},
        {"team_smoke": True},
        {"check": False},
        {"repair_rounds": False},
        {"max_tasks": 1.5},
    ],
)
async def test_retry_does_not_reconfigure_a_build(
    form: Presses, change: dict[str, Any]
) -> None:
    """Do not send role, gate, trial or non-integer overrides to the service."""
    form.answer = _retry_document
    answer = await form.press(OWNER, RETRY, {"id": str(FORM_ID), **change})
    assert answer.status_code == 422
    assert not any(call.method == "POST" for call in form.calls)


async def test_retry_cannot_replace_or_clear_a_reserved_credential(
    form: Presses,
) -> None:
    """Reusing a request ID must leave the original builder choice intact."""
    original = _save(form)
    other = _save(form, label="Another account")
    started = await form.press(OWNER, START, _sent(builder=_role("codex", original)))
    assert started.status_code == 200
    form.answer = _retry_document
    for pick in (str(other.credential_id), None):
        sent = {"id": str(FORM_ID), "roles": {"builder": pick}}
        answer = await form.press(OWNER, RETRY, sent)
        assert answer.status_code == 409
        assert _kept(form) == [
            (WORKFLOW, FORM_ID, "", "builder", "codex", original.credential_id)
        ]


@pytest.mark.parametrize("explicit", [False, True])
async def test_a_retry_uuid_binds_even_an_empty_set_of_choices(
    form: Presses, explicit: bool
) -> None:
    """Neither another retry nor a normal start may change a queued child's choices."""
    form.answer = _retry_document
    key = _save(form)
    other = _save(form, label="Another account")
    original = {"builder": str(key.credential_id)} if explicit else {}
    sent = {"id": str(FORM_ID), "roles": original}
    assert (await form.press(OWNER, RETRY, sent)).status_code == 200
    before = _kept(form)
    for changed in (
        {"builder": str(other.credential_id)},
        {**original, "solver": str(key.credential_id)},
    ):
        refused = await form.press(OWNER, RETRY, {**sent, "roles": changed})
        assert refused.status_code == 409
    if explicit:
        for cleared in ({}, {"builder": None}):
            assert (
                await form.press(OWNER, RETRY, {**sent, "roles": cleared})
            ).status_code == 409
    again = await form.press(OWNER, START, _sent(builder=_role("codex", other)))
    assert again.status_code == 409
    assert _kept(form) == before
    assert len([call for call in form.calls if call.method == "POST"]) == 1


async def test_retry_replay_matches_the_fixed_cli_after_normalization(
    form: Presses,
) -> None:
    """A key bound to agy must stay with that CLI."""
    key = _save(form, CredentialProvider.ANTIGRAVITY)
    cli = "agy"

    def service(request: httpx.Request) -> httpx.Response:
        """Offer the requested agent on the builder role."""
        response = _retry_document(request)
        if request.url.path.endswith("/retry-form"):
            doc = response.json()
            doc["retry_form"]["roles"]["builder"]["cli"] = cli
            return httpx.Response(200, json=doc)
        return response

    form.answer = service
    sent = {"id": str(FORM_ID), "roles": {"builder": str(key.credential_id)}}
    assert (await form.press(OWNER, RETRY, sent)).status_code == 200
    assert (await form.press(OWNER, RETRY, sent)).status_code == 200
    cli = "codex"
    assert (await form.press(OWNER, RETRY, sent)).status_code == 409
    assert _kept(form) == [
        MARKER,
        (WORKFLOW, FORM_ID, "", "builder", "antigravity-cli", key.credential_id),
    ]


@pytest.mark.parametrize("deleted", [False, True])
async def test_retry_recovery_keeps_a_withdrawn_choice(
    form: Presses, deleted: bool
) -> None:
    """A receipt survives revocation or deletion without replacing a removed choice."""
    form.answer = _retry_document
    key = _save(form)
    sent = {"id": str(FORM_ID), "roles": {"builder": str(key.credential_id)}}
    assert (await form.press(OWNER, RETRY, sent)).status_code == 200
    if deleted:
        form.store.rows.remove(key)
        for choice in form.store.choices():
            if choice.credential_id == key.credential_id:
                choice.credential_id = None
    else:
        key.revoked_at = NOW
    before = _kept(form)
    assert (await form.press(OWNER, RETRY, sent)).status_code == 200
    if deleted:
        other = _save(form, label="Other")
        replay = {**sent, "roles": {"builder": str(other.credential_id)}}
        assert (await form.press(OWNER, RETRY, replay)).status_code == 200
    assert (await form.press(OWNER, RETRY, {"id": str(FORM_ID)})).status_code == 409
    assert _kept(form) == before
    fresh = await form.press(OWNER, RETRY, {**sent, "id": str(uuid4())})
    assert fresh.status_code == 409
    assert _kept(form) == before


async def test_retry_rejects_a_foreign_pick_before_reserving_any_role(
    form: Presses,
) -> None:
    """A bad second pick must leave the UUID free for a corrected submission."""
    form.answer = _retry_document
    key = _save(form)
    foreign = _save(form, user_id=STRANGER.user_id)
    roles = {"builder": str(key.credential_id), "solver": str(foreign.credential_id)}
    answer = await form.press(OWNER, RETRY, {"id": str(FORM_ID), "roles": roles})
    assert answer.status_code == 409
    assert _kept(form) == []
    assert not any(call.method == "POST" for call in form.calls)


async def test_retry_recovers_a_lost_answer_after_the_map_expires(
    form: Presses,
) -> None:
    """A refused form must still let the service look up an existing child."""
    key = _save(form)
    limits = {"id": str(FORM_ID), "max_tasks": 2}
    sent = {**limits, "roles": {"builder": str(key.credential_id)}}
    lost = False

    def service(request: httpx.Request) -> httpx.Response:
        """Lose the first reply and report missing inputs on the next form read."""
        nonlocal lost
        response = _retry_document(request)
        if request.method == "POST" and not lost:
            lost = True
            raise httpx.ReadError("reply lost")
        if lost and request.url.path.endswith("/retry-form"):
            doc = response.json()
            doc["retry_form"].update(
                refused={"code": "map_missing", "summary": "Map the workflow again."},
                roles=None,
                gates=None,
                mapped=None,
                actions=[],
                fields=[],
            )
            return httpx.Response(200, json=doc)
        return response

    form.answer = service
    assert (await form.press(OWNER, RETRY, sent)).status_code == 503
    assert form.store.log[-2:] == TOLD
    replay = await form.press(OWNER, RETRY, sent)
    assert replay.status_code == 200
    assert replay.json()["evals"][0]["retry_of"] == EVAL
    assert json.loads(form.calls[-1].content) == limits
    assert (await form.press(OWNER, RETRY, limits)).status_code == 409
    assert _kept(form) == [
        MARKER,
        (WORKFLOW, FORM_ID, "", "builder", "codex", key.credential_id),
    ]


@pytest.mark.parametrize("master", [False, True], ids=["lane", "master-source"])
async def test_retry_stops_when_the_parent_lane_is_being_removed(
    form: Presses, master: bool
) -> None:
    """Removing a lane blocks retries of its own builds and masters drawing from it."""
    form.answer = lambda request: _retry_document(request, master=master)
    assert (await form.get(OWNER, RETRY_FORM)).status_code == 200
    form.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=100),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )
    hidden = await form.get(OWNER, RETRY_FORM)
    assert (hidden.status_code, hidden.content) == NOT_FOUND
    refused = await form.press(OWNER, RETRY, {"id": str(FORM_ID)})
    assert refused.status_code == 409
    assert not any(call.method == "POST" for call in form.calls)


async def test_retry_rechecks_ownership_after_reading_the_form(form: Presses) -> None:
    """A workflow deleted during preflight must disappear before the service write."""
    form.answer = _retry_document
    assert (await form.get(OWNER, RETRY_FORM)).status_code == 200

    def delete_after_read(request: httpx.Request) -> httpx.Response:
        """Remove the workflow after the service receives the owner's claim."""
        response = _retry_document(request)
        if request.url.path.endswith("/retry-form"):
            form.store.rows[:] = [
                row for row in form.store.rows if row.folder_id != WORKFLOW
            ]
        return response

    form.answer = delete_after_read
    refused = await form.press(OWNER, RETRY, {"id": str(FORM_ID)})
    assert (refused.status_code, refused.content) == NOT_FOUND
    assert not any(call.method == "POST" for call in form.calls)
    hidden = await form.get(OWNER, RETRY_FORM)
    assert (hidden.status_code, hidden.content) == NOT_FOUND


BUILD_FORM = f"{ONE}/build-form"
BUILD_START = f"{ONE}/build"
BUILD_FORM_DOC = {
    "format": 1,
    "build_form": {
        "parent": EVAL,
        "round": ROUND,
        "mapped": {
            "repository": "acme/toolkit",
            "folder": "plugins/shop",
            "commit": "abc1234",
            "must_do": "Check order",
            "scenarios": "Late webhook",
            "success_criteria": "Order settled",
            "network": "open",
            "mcps": ["ORDER_API"],
            "use_refinement_rubric": True,
            "members": ["lead", "worker"],
            "runs": ["mac/run-1"],
            "team_timeout_seconds": 900,
        },
        "fields": [],
        "roles": [],
        "time_limits_help": "",
        "actions": [{"id": "start", "label": "Build from this map"}],
        "refused": None,
    },
}


async def test_build_form_and_build_reject_forged_fields_and_scope_to_owned_workflow(
    form: Presses,
) -> None:
    """Owner reads build-form with workflow; forged fields 422; build saves picks."""
    builds = _save(form)

    def _service(request: httpx.Request) -> httpx.Response:
        claim = _claim(request)
        if claim["owner"] != OWNER.user_id or str(WORKFLOW) not in claim["workflows"]:
            return httpx.Response(404, json={"error": "not_found"})
        if (
            request.method == "GET"
            and request.url.path == f"/v1/evals/{EVAL}/build-form"
        ):
            return httpx.Response(200, json=BUILD_FORM_DOC)
        if request.method == "POST" and request.url.path == f"/v1/evals/{EVAL}/build":
            return httpx.Response(200, json=DOCUMENT)
        return httpx.Response(404, json={"error": "not_found"})

    form.answer = _service
    read = await form.get(OWNER, BUILD_FORM)
    assert read.status_code == 200, read.text
    assert read.json() == {**BUILD_FORM_DOC, "workflow": str(WORKFLOW)}

    foreign = await form.get(SHAREE, BUILD_FORM)
    assert (foreign.status_code, foreign.content) == NOT_FOUND

    forged = {
        "id": str(FORM_ID),
        "roles": {"builder": _role("codex", builds)},
        "must_do": "Injected objective",
    }
    rejected = await form.press(OWNER, BUILD_START, forged)
    assert rejected.status_code == 422, rejected.text
    assert _kept(form) == []

    payload = {
        "id": str(FORM_ID),
        "roles": {"builder": _role("codex", builds), "solver": _role("codex")},
        "max_tasks": 2,
        "lint": True,
        "check": False,
    }
    started = await form.press(OWNER, BUILD_START, payload)
    assert (started.status_code, started.json()) == (200, DOCUMENT), started.text
    assert _kept(form) == [
        (WORKFLOW, FORM_ID, "", "builder", "codex", builds.credential_id)
    ]
    post_call = form.calls[-1]
    assert (post_call.method, post_call.url.path) == ("POST", f"/v1/evals/{EVAL}/build")
    assert json.loads(post_call.content) == {
        "id": str(FORM_ID),
        "roles": {
            "builder": {"cli": "codex", "model": "a-model", "effort": ""},
            "solver": {"cli": "codex", "model": "a-model", "effort": ""},
        },
        "max_tasks": 2,
        "lint": True,
        "check": False,
    }


async def test_build_form_and_build_resolve_owning_workflow_across_claim_batches(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-workflow owners resolve the exact workflow via /v1/rounds/{round}."""
    monkeypatch.setattr(refinement_claim, "WORKFLOWS_PER_CLAIM", 2)
    second = UUID(int=10)
    third = UUID(int=11)
    form.store.rows += [
        _workflow(second, OWNER.user_id),
        _workflow(third, OWNER.user_id),
    ]
    form.store.rows.append(
        TraceFolderShare(folder_id=ADMINS_WORKFLOW, user_id=OWNER.user_id)
    )
    builds = _save(form)

    def _service(request: httpx.Request) -> httpx.Response:
        claimed = _claim(request)["workflows"]
        assert str(ADMINS_WORKFLOW) not in claimed
        if str(second) not in claimed:
            return httpx.Response(404, json={"error": "not_found"})
        if (
            request.method == "GET"
            and request.url.path == f"/v1/evals/{EVAL}/build-form"
        ):
            return httpx.Response(200, json=BUILD_FORM_DOC)
        if request.method == "GET" and request.url.path == f"/v1/rounds/{ROUND}":
            return httpx.Response(
                200,
                json={
                    "rounds": [{"id": ROUND, "workflow": str(second), "lane": "mac"}]
                },
            )
        if request.method == "POST" and request.url.path == f"/v1/evals/{EVAL}/build":
            assert claimed == [str(second)]
            return httpx.Response(200, json=DOCUMENT)
        return httpx.Response(404, json={"error": "not_found"})

    form.answer = _service
    read = await form.get(OWNER, BUILD_FORM)
    assert (read.status_code, read.json()["workflow"]) == (200, str(second))

    started = await form.press(
        OWNER,
        BUILD_START,
        {"id": str(FORM_ID), "roles": {"builder": _role("codex", builds)}},
    )
    assert started.status_code == 200, started.text
    assert _kept(form) == [
        (second, FORM_ID, "", "builder", "codex", builds.credential_id)
    ]


@pytest.mark.parametrize(
    "extra",
    [
        {"must_do": "override"},
        {"scenarios": "override"},
        {"success_criteria": "override"},
        {"network": "open"},
        {"mcps": ["ORDER_API"]},
        {"commit": "deadbeef"},
        {"folder": "other"},
        {"map_only": True},
        {"use_refinement_rubric": False},
        {"team_smoke": True},
        {"team_timeout_minutes": 10},
        {"type": "mac"},
        {"max_tasks": True},
    ],
)
async def test_build_from_map_rejects_forged_or_wrongly_typed_fields(
    form: Presses, extra: dict[str, Any]
) -> None:
    """Strict extra-forbid and typed fields reject mapped or non-build inputs."""
    body = {"id": str(FORM_ID), "roles": {"builder": _role("codex")}, **extra}
    answer = await form.press(OWNER, BUILD_START, body)
    assert (answer.status_code, form.calls, _kept(form)) == (422, [], [])


@pytest.mark.parametrize(
    ("code", "summary"),
    [
        ("not_mapped", "Choose a completed map-only team eval."),
        ("map_missing", "The saved build inputs are missing. Map the workflow again."),
        (
            "map_changed",
            "The saved map no longer matches its inputs. Map the workflow again.",
        ),
        ("different_form", "Open a new form for this eval"),
    ],
)
async def test_build_from_map_refusals_pass_summary_without_notifying(
    form: Presses, code: str, summary: str
) -> None:
    """409 refusals from POST /v1/evals/{id}/build surface the summary cleanly."""

    def _service(request: httpx.Request) -> httpx.Response:
        if (
            request.method == "GET"
            and request.url.path == f"/v1/evals/{EVAL}/build-form"
        ):
            return httpx.Response(200, json=BUILD_FORM_DOC)
        return httpx.Response(409, json={"error": code, "summary": summary})

    form.answer = _service
    answer = await form.press(
        OWNER, BUILD_START, {"id": str(FORM_ID), "roles": {"builder": _role("codex")}}
    )
    assert (answer.status_code, answer.json()) == (409, {"detail": summary})
    assert not any(entry.startswith("notify ") for entry in form.store.log)


async def test_build_from_map_is_unhurried_and_notifies_on_unavailable(
    form: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building from a map runs unhurried and notifies on 503 after upstream error."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    async def _slow(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=BUILD_FORM_DOC)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=DOCUMENT)

    form.answer = _slow
    ok = await form.press(
        OWNER, BUILD_START, {"id": str(FORM_ID), "roles": {"builder": _role("codex")}}
    )
    assert ok.status_code == 200

    form.store.log.clear()

    def _outage(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=BUILD_FORM_DOC)
        return httpx.Response(503)

    form.answer = _outage
    down = await form.press(
        OWNER, BUILD_START, {"id": str(FORM_ID), "roles": {"builder": _role("codex")}}
    )
    assert (down.status_code, down.json()) == (503, {"detail": UNAVAILABLE})
    assert f"notify refinement_evals:{OWNER.user_id}" in form.store.log


async def test_build_from_map_hides_and_blocks_deleting_lane_and_bad_credentials(
    form: Presses,
) -> None:
    """Deleting lane returns 404 on GET and 409 on POST before saving credentials."""
    from ge_api.services.data_removals import LANE_DELETING

    def _service(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/evals/{EVAL}/build-form":
            return httpx.Response(200, json=BUILD_FORM_DOC)
        if request.url.path == f"/v1/rounds/{ROUND}":
            return httpx.Response(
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
        return httpx.Response(200, json=DOCUMENT)

    form.answer = _service
    bad_cred = await form.press(
        OWNER,
        BUILD_START,
        {"id": str(FORM_ID), "roles": {"builder": _role("codex", uuid4())}},
    )
    assert bad_cred.status_code == 409
    assert [c.method for c in form.calls] == ["GET"]
    assert _kept(form) == []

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
    good = _save(form, label="good")
    hidden = await form.get(OWNER, BUILD_FORM)
    blocked = await form.press(
        OWNER,
        BUILD_START,
        {"id": str(FORM_ID), "roles": {"builder": _role("codex", good)}},
    )
    assert (hidden.status_code, hidden.content) == NOT_FOUND
    assert (blocked.status_code, blocked.json(), _kept(form)) == (
        409,
        {"detail": LANE_DELETING},
        [],
    )


async def test_build_from_map_rejects_bad_ids_and_unconfigured_service(
    world: Presses,
) -> None:
    """Invalid eval IDs and unconfigured refinement return 404 without calling out."""
    for bad in ("Eval-1", "%2e%2e", ".hidden"):
        assert (await world.get(OWNER, f"{LIST}/{bad}/build-form")).status_code == 404
        assert (
            await world.press(
                OWNER,
                f"{LIST}/{bad}/build",
                {"id": str(FORM_ID), "roles": {"builder": _role("codex")}},
            )
        ).status_code == 404
    assert world.calls == []

    world.settings["refinement_service_url"] = ""
    assert (await world.get(OWNER, BUILD_FORM)).status_code == 404
    assert (
        await world.press(
            OWNER,
            BUILD_START,
            {"id": str(FORM_ID), "roles": {"builder": _role("codex")}},
        )
    ).status_code == 404
    assert world.calls == []
