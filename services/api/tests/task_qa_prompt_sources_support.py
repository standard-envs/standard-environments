"""Prompt citations retain the authorized bytes even after their workspace changes."""

from uuid import UUID, uuid4

import pytest
from plugin_runs_api_support import ADMIN
from test_prompt_workspaces_api import ORCHESTRATOR, _linked, _put
from test_repo_imports_api import _imports
from test_repo_imports_api import repo as repo  # noqa: F401
from task_qa_api_support import message, runtime
from task_qa_api_support import qa as qa
from task_tree_api_support import _published_task

from ge_api.db.tables.task_qa import TaskQaTurn
from ge_api.services.authoring import (
    _stored_harbor_digest,
    create_or_resume_draft,
    write_draft_file,
)
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.scrubber import scrub


async def read_selected(client, session, row, path):
    """Use the real runtime tool transaction so the cited source must survive reload."""
    turn, _ = await message(client, row)
    route, headers = await runtime(session, row)
    assert (await client.post(route + "/next", headers=headers)).status_code == 200
    response = await client.post(
        route + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "read_prompt",
            "arguments": {"path": path},
        },
    )
    assert response.status_code == 200, response.text
    return turn, route, headers, response.json()


async def assert_retained(client, session, storage, row, turn, value):
    """A persisted citation grants only its owner's exact source, with masked text."""
    source = value["source"]
    prefix = f"/task-qa/{row['session_id']}/turns/{turn['turn_id']}/sources/"
    assert source["url"].startswith(prefix)
    saved = await session.get(TaskQaTurn, UUID(turn["turn_id"]), populate_existing=True)
    assert source in saved.evidence
    route = (
        f"/task-qa/sessions/{row['session_id']}/turns/{turn['turn_id']}"
        f"/sources/{source['source_id']}"
    )
    response = await client.get(route, headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert response.json()["content"] == scrub(value["content"])
    assert response.json()["source"] == source
    with storage.open_reader(
        source["digest"], expected_size=source["size_bytes"]
    ) as stream:
        assert stream.read() == value["content"].encode()
    assert (
        await client.get(route, headers=as_user("dev-contributor"))
    ).status_code == 404
    assert (
        await client.get(route.rsplit("/", 1)[0] + "/unknown", headers=as_user(ADMIN))
    ).status_code == 404
    assert (
        await client.get(
            route.replace(turn["turn_id"], str(uuid4())), headers=as_user(ADMIN)
        )
    ).status_code == 404




