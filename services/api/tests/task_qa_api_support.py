"""Conversation isolation, event fencing, approval and prompt-only boundaries."""

from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

from plugin_runs_api_support import (
    ADMIN,
)

from ge_api.db.tables.task_qa import (
    TaskQaSession,
)
from ge_api.services.task_qa import digest
from ge_api.testing import as_user


async def message(client, row):
    """Submit a concrete question under an idempotency key."""
    body = {
        "request_id": str(uuid4()),
        "message": "Why did this task fail?",
        "context_revision": row["context_revision"],
    }
    response = await client.post(
        f"/task-qa/sessions/{row['session_id']}/messages",
        json=body,
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    return response.json(), body


async def runtime(session, row):
    """Install the fenced lease the worker persists before starting its container."""
    stored = await session.get(
        TaskQaSession, UUID(row["session_id"]), populate_existing=True
    )
    stored.generation, stored.status = 1, "starting"
    stored.token_hash = hashlib.sha256(b"private-capability").hexdigest()
    await session.commit()
    return f"/task-qa/runtime/{row['session_id']}/1", {
        "X-QA-Capability": "private-capability"
    }


async def candidate(client, session, qa):
    """Prepare a concrete instruction diff through the capability-authenticated tool."""
    row, context = qa
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    await client.post(path + "/next", headers=headers)
    response = await client.post(
        path + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Specify output format",
                "changes": [
                    {
                        "path": context["editable_paths"][0],
                        "base_digest": digest(b"Do the thing.\n"),
                        "content": "Return JSON with the requested result.\n",
                    }
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    return (
        f"/task-qa/sessions/{row['session_id']}/proposals/"
        f"{response.json()['proposal_id']}"
    )
