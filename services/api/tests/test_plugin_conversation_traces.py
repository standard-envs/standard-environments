"""Settings lists a chat plugin's conversations with the traces each kept, for admins:
every user's masked native log and the ATIF made from it, downloadable one by one or
together, and never the conversation's messages."""

from __future__ import annotations

import io
import json
import zipfile
from uuid import uuid4

import pytest
from test_analyses_api import OWNER
from test_chat_plugin_access import CHAT, _launch, _own_pick, _start
from test_plugin_runs_api import ADMIN
from test_task_qa_api import chat as chat  # noqa: F401 -- fixture
from test_task_qa_api import qa as qa  # noqa: F401 -- fixture
from test_task_qa_api import runtime

from ge_api.testing import as_user

NATIVE_PATH = ".claude/projects/-work/0b9d7c1e.jsonl"
NATIVE = b'{"type":"user","message":{"role":"user","content":"What can I measure?"}}\n'
ATIF = json.dumps(
    {
        "schema_version": "ATIF-v1.6",
        "session_id": "0b9d7c1e",
        "agent": {"name": "claude-code", "version": "2.1.319"},
        "steps": [{"step_id": 1, "source": "user", "message": "What can I measure?"}],
    }
).encode()


@pytest.fixture
async def traced(client, session, chat, bundle_storage):  # noqa: ANN001, ANN201
    """A contributor's conversation whose runtime checkpointed a native log and its
    ATIF, in the fields `plugin_session._stage_checkpoint` writes."""
    await _launch(client, session, CHAT, "everyone")
    await _own_pick(client, OWNER, CHAT)
    started = (await _start(client, OWNER)).json()
    native = await bundle_storage.put_bytes(NATIVE)
    atif = await bundle_storage.put_bytes(ATIF)
    path, headers = await runtime(session, started)
    assert (await client.post(path + "/next", headers=headers)).status_code == 200
    saved = await client.post(
        path + "/events",
        json={
            "event_id": str(uuid4()),
            "turn_id": None,
            "kind": "checkpoint",
            "payload": {
                "thread_id": "0b9d7c1e",
                "digest": native.digest,
                "artifacts": [
                    {
                        "path": NATIVE_PATH,
                        "digest": native.digest,
                        "format": "native",
                        "atif_status": "converted",
                        "size_bytes": len(NATIVE),
                    },
                    {
                        "path": NATIVE_PATH + ".atif.json",
                        "digest": atif.digest,
                        "format": "atif",
                        "size_bytes": len(ATIF),
                    },
                ],
                "token_totals": {},
            },
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return started


async def test_an_admin_lists_every_users_conversations_with_their_traces(
    client, traced
) -> None:
    """Another user's conversation is listed beside the admin's own, with its files,
    and the row carries no message or title."""
    listed = await client.get(
        f"/settings/plugins/{CHAT}/conversations", headers=as_user(ADMIN)
    )

    assert listed.status_code == 200, listed.text
    rows = {row["session_id"]: row for row in listed.json()}
    assert {row["owner_id"] for row in rows.values()} == {OWNER, ADMIN}
    newest = rows[traced["session_id"]]
    assert newest["owner_id"] == OWNER
    assert (newest["agent"], newest["model"]) == ("codex", "gpt-6-luna")
    assert newest["files"] == [
        {
            "index": 0,
            "path": NATIVE_PATH,
            "format": "native",
            "atif_status": "converted",
            "size_bytes": len(NATIVE),
        },
        {
            "index": 1,
            "path": NATIVE_PATH + ".atif.json",
            "format": "atif",
            "atif_status": None,
            "size_bytes": len(ATIF),
        },
    ]
    assert not {"title", "turns", "context"} & set(newest)


async def test_an_admin_downloads_another_users_atif_and_the_whole_archive(
    client, traced
) -> None:
    """The ATIF downloads as stored, and the archive holds both files by their paths."""
    base = f"/settings/plugins/conversations/{traced['session_id']}"

    one = await client.get(base + "/files/1", headers=as_user(ADMIN))
    every = await client.get(base + "/archive", headers=as_user(ADMIN))
    missing = await client.get(base + "/files/2", headers=as_user(ADMIN))

    assert one.status_code == 200, one.text
    assert one.content == ATIF
    assert every.status_code == 200, every.text
    archive = zipfile.ZipFile(io.BytesIO(every.content))
    root = f"conversation-{traced['session_id']}/"
    assert {name: archive.read(name) for name in archive.namelist()} == {
        root + NATIVE_PATH: NATIVE,
        root + NATIVE_PATH + ".atif.json": ATIF,
    }
    assert missing.status_code == 404, missing.text


async def test_only_admins_reach_the_conversation_traces(client, traced) -> None:
    """The owner keeps their chat's own export; Settings' list and files are admins'."""
    base = f"/settings/plugins/conversations/{traced['session_id']}"

    for path in (
        f"/settings/plugins/{CHAT}/conversations",
        base + "/files/1",
        base + "/archive",
    ):
        refused = await client.get(path, headers=as_user(OWNER))
        assert refused.status_code == 403, (path, refused.text)
    own = await client.get(
        f"/task-qa/sessions/{traced['session_id']}/artifacts/1", headers=as_user(OWNER)
    )
    assert own.status_code == 200, own.text
    assert own.content == ATIF


async def test_a_one_shot_plugin_has_no_conversations(client, chat) -> None:
    """The list is a chat plugin's; a one-shot plugin's runs stay on their own route."""
    refused = await client.get(
        "/settings/plugins/run-analysis/conversations", headers=as_user(ADMIN)
    )

    assert refused.status_code == 422, refused.text
