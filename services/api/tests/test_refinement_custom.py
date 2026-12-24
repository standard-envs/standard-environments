"""A refinement a person asks for: what the press sends, and how the list names runs."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from refinement_store_support import connected_source
from test_refinement_presses import (
    ENDED,
    ONE,
    RUN,
    STARTED,
    Presses,
    Rows,
    _document,
    world,
)
from test_refinement_routes import NOW, OWNER, SERVICE_URL, SHAREE, WORKFLOW

from ge_api.db.tables import WorkflowRepository
from ge_api.services import refinement_service

__all__ = ["world"]

SOURCE = UUID(int=70)
CUSTOM = f"{ONE}/refinements"
ADDRESS = f"{SERVICE_URL}/v1/workflows/{WORKFLOW}/refinements"
TYPED = {
    "id": str(UUID(int=42)),
    "lane": "mac",
    "run": "f-nightly",
    "goal": "",
    "wrong": "Reviews come too late",
    "notes": "",
}


class Selected(list[Any]):
    """Selected rows, read either by walking them or as a session's result."""

    def one_or_none(self) -> Any:
        """The one row, or None."""
        return self[0] if self else None

    def all(self) -> list[Any]:
        """Every row."""
        return self


class Results(Rows):
    """Rows whose selects also read as a result, as the repository read asks."""

    async def execute(self, statement: Any) -> Any:
        """The selected rows with `one_or_none` and `all`."""
        found = await super().execute(statement)
        return Selected(found) if isinstance(found, list) else found


@pytest.fixture
def linked(world: Presses) -> Presses:
    """The presses' app, its workflow linked to one folder of a repository."""
    rows = world.store.rows
    world.store = Results()
    world.store.rows = [
        *rows,
        connected_source(SOURCE, 77),
        WorkflowRepository(
            workflow_id=WORKFLOW, source_id=SOURCE, folder="checkout", linked_at=NOW
        ),
    ]
    return world


async def test_a_press_sends_the_typed_words_with_the_apps_own_facts(
    linked: Presses,
) -> None:
    """Break: the run's facts or the linked folder left out, or a text changed."""
    answer = await linked.press(OWNER, CUSTOM, TYPED)

    assert answer.status_code == 200
    (call,) = linked.calls
    assert (call.method, str(call.url)) == ("POST", ADDRESS)
    assert json.loads(call.content) == {
        **TYPED,
        "run_id": str(RUN),
        "started_at": STARTED.isoformat(),
        "ended_at": ENDED.isoformat(),
        "repository_id": 77,
        "folder": "checkout",
    }


async def test_a_folder_named_by_the_browser_is_not_sent_on(linked: Presses) -> None:
    """Break: the browser choosing the repository or folder the machine works in."""
    answer = await linked.press(OWNER, CUSTOM, {**TYPED, "folder": "other"})
    assert (answer.status_code, linked.calls) == (422, [])


async def test_a_workflow_with_no_repository_says_so(world: Presses) -> None:
    """Break: a press sent with no repository, or a refusal the page cannot read."""
    rows = world.store.rows
    world.store = Results()
    world.store.rows = rows
    answer = await world.press(OWNER, CUSTOM, TYPED)
    assert (answer.status_code, answer.json(), world.calls) == (
        409,
        {"detail": "Link a repository to this workflow first."},
        [],
    )


async def test_the_press_is_waited_for(
    linked: Presses, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Break: the short limit on a press that starts a machine, read as failed."""
    monkeypatch.setattr(refinement_service, "STEP_SECONDS", 0.01)

    async def slow(request: httpx.Request) -> httpx.Response:
        """A service that answers only after the app's limit."""
        await asyncio.sleep(0.1)
        return _document(request)

    linked.answer = slow
    assert (await linked.press(OWNER, CUSTOM, TYPED)).status_code == 200


async def test_the_list_names_each_rows_run_and_pages_by_the_last_id(
    linked: Presses,
) -> None:
    """Break: a row headed by its run's folder, or the cursor dropped."""
    row = {"id": TYPED["id"], "lane": "mac", "run": "f-nightly"}
    gone = {"id": str(UUID(int=43)), "lane": "mac", "run": "f-gone"}
    linked.answer = lambda _request: httpx.Response(
        200, json={"format": 1, "refinements": [row, gone], "earlier": 3}
    )

    answer = await linked.get(SHAREE, CUSTOM, params={"before": TYPED["id"]})

    assert str(linked.calls[0].url) == f"{ADDRESS}?before={TYPED['id']}"
    assert answer.json()["refinements"] == [{**row, "run_name": "nightly"}, gone]
    assert answer.json()["earlier"] == 3
