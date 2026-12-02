"""Prompt citations retain the authorized bytes even after their workspace changes."""

from task_qa_api_support import message, runtime
from task_qa_api_support import qa as qa
from test_repo_imports_api import repo as repo  # noqa: F401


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
