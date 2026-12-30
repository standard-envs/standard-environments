"""A refinement a person asks for: what the press sends, and how the list names runs."""

from __future__ import annotations

import asyncio
import json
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
    _document,
    world,
)
from test_refinement_routes import NOW, OWNER, SERVICE_URL, SHAREE, WORKFLOW

from ge_api.db.tables import DataRemoval, WorkflowLaneRepository, WorkflowRepository
from ge_api.services import refinement_service
from ge_api.services.data_removals import LANE_DELETING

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


@pytest.fixture
def workflow_linked(world: Presses) -> Presses:
    """The presses' app, its workflow linked to one folder of a repository."""
    world.store.rows = [
        *world.store.rows,
        connected_source(SOURCE, 77),
        WorkflowRepository(
            workflow_id=WORKFLOW, source_id=SOURCE, folder="checkout", linked_at=NOW
        ),
    ]
    return world


@pytest.fixture
def linked(workflow_linked: Presses) -> Presses:
    """The run's lane explicitly linked to the same repository and folder."""
    workflow_linked.store.rows.append(
        WorkflowLaneRepository(
            workflow_id=WORKFLOW,
            lane=TYPED["lane"],
            source_id=SOURCE,
            folder="checkout",
            linked_at=NOW,
        )
    )
    return workflow_linked


async def test_a_press_sends_the_typed_words_with_the_apps_own_facts(
    workflow_linked: Presses,
) -> None:
    """Forward the inherited repository and folder with the original lane and text."""
    answer = await workflow_linked.press(OWNER, CUSTOM, TYPED)

    assert answer.status_code == 200
    (call,) = workflow_linked.calls
    assert (call.method, str(call.url)) == ("POST", ADDRESS)
    assert json.loads(call.content) == {
        **TYPED,
        "run_id": str(RUN),
        "started_at": STARTED.isoformat(),
        "ended_at": ENDED.isoformat(),
        "repository_id": 77,
        "folder": "checkout",
    }


async def test_a_custom_press_only_uses_its_runs_lane(workflow_linked: Presses) -> None:
    """Ignore the workflow link when the named lane has a different repository."""
    source = UUID(int=71)
    workflow_linked.store.rows.extend(
        [
            connected_source(source, 78),
            WorkflowLaneRepository(
                workflow_id=WORKFLOW,
                lane=TYPED["lane"],
                source_id=source,
                folder="skills",
                linked_at=NOW,
            ),
        ]
    )

    answer = await workflow_linked.press(OWNER, CUSTOM, TYPED)

    assert answer.status_code == 200
    (call,) = workflow_linked.calls
    body = json.loads(call.content)
    assert (body["lane"], body["repository_id"], body["folder"]) == (
        "mac",
        78,
        "skills",
    )


async def test_a_folder_named_by_the_browser_is_not_sent_on(linked: Presses) -> None:
    """Break: the browser choosing the repository or folder the machine works in."""
    answer = await linked.press(OWNER, CUSTOM, {**TYPED, "folder": "other"})
    assert (answer.status_code, linked.calls) == (422, [])


async def test_a_lane_with_no_repository_says_so(world: Presses) -> None:
    """Neither the lane nor the workflow has a link to start with."""
    answer = await world.press(OWNER, CUSTOM, TYPED)
    assert (answer.status_code, answer.json(), world.calls) == (
        409,
        {"detail": "Link a repository to the workflow or this lane first."},
        [],
    )


@pytest.mark.parametrize("lane", [None, "  ", "a/b"])
async def test_a_custom_start_with_an_invalid_lane_never_reaches_the_service(
    linked: Presses, lane: str | None
) -> None:
    """A custom start must name a valid run lane."""
    answer = await linked.press(OWNER, CUSTOM, TYPED | {"lane": lane})
    assert (answer.status_code, linked.calls) == (422, [])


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


async def test_custom_refinements_block_and_hide_deleting_lane(linked: Presses) -> None:
    """Open lane removals refuse custom starts (409) and hide rows from list reads."""
    linked.store.rows.append(
        DataRemoval(
            removal_id=UUID(int=95),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        )
    )
    blocked = await linked.press(OWNER, CUSTOM, TYPED)
    assert (blocked.status_code, blocked.json(), linked.calls) == (
        409,
        {"detail": LANE_DELETING},
        [],
    )
    mac_row = {"id": TYPED["id"], "lane": "mac", "run": "f-nightly"}
    linux_row = {"id": str(UUID(int=44)), "lane": "linux", "run": "f-other"}
    linked.answer = lambda _r: httpx.Response(
        200,
        json={
            "format": 1,
            "refinements": [mac_row, linux_row],
            "refinement_texts": [
                {"id": mac_row["id"], "goal": "Mac"},
                {"id": linux_row["id"], "goal": "Linux"},
            ],
        },
    )
    listed = (await linked.get(OWNER, CUSTOM)).json()
    assert listed["refinements"] == [linux_row]
    assert listed["refinement_texts"] == [{"id": linux_row["id"], "goal": "Linux"}]
