"""PATCH /drafts/{id}/config — the authoring form's structured write path.

The contract under test: field-level edits land as ordinary task.toml
revisions (same identity enforcement, same optimistic concurrency as a raw
file write), and the rewrite is style-preserving -- a form save must never
clobber comments or ordering an author can see in the raw file.
"""

from __future__ import annotations

import tomllib

from ge_api.testing import as_user


async def _new_draft(client, users) -> dict:
    response = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "widget", "description": "start"},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _read_toml(client, users, draft_id: str) -> str:
    response = await client.get(
        f"/drafts/{draft_id}/files/task.toml",
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 200, response.text
    return response.json()["content"]


async def test_patch_updates_fields_and_preserves_style(client, users) -> None:
    draft = await _new_draft(client, users)
    before = await _read_toml(client, users, draft["draft_id"])
    assert "# --- ge profile" in before

    response = await client.patch(
        f"/drafts/{draft['draft_id']}/config",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "description": "a better description",
            "keywords": ["demo", "finance"],
            "metadata": {"difficulty": "medium"},
            "environment": {
                "cpus": 2,
                "memory_mb": 4096,
                "network_mode": "no-network",
            },
            "agent_timeout_sec": 900.0,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["current"]["sequence"] == draft["current"]["sequence"] + 1

    after = await _read_toml(client, users, draft["draft_id"])
    parsed = tomllib.loads(after)
    assert parsed["task"]["description"] == "a better description"
    assert parsed["task"]["keywords"] == ["demo", "finance"]
    assert parsed["metadata"] == {"difficulty": "medium"}
    assert parsed["environment"]["cpus"] == 2
    assert parsed["environment"]["memory_mb"] == 4096
    assert parsed["environment"]["network_mode"] == "no-network"
    assert parsed["agent"]["timeout_sec"] == 900.0
    # Untouched fields survive, and identity is not patchable at all.
    assert parsed["task"]["name"] == "acme/widget"
    assert parsed["environment"]["docker_image"] == "ge-minimal:0.1.0"
    # Style preservation: the scaffold's comment block is still there.
    assert "# --- ge profile" in after


async def test_patch_with_stale_revision_conflicts(client, users) -> None:
    draft = await _new_draft(client, users)
    first = await client.patch(
        f"/drafts/{draft['draft_id']}/config",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "description": "first edit",
        },
    )
    assert first.status_code == 200, first.text

    stale = await client.patch(
        f"/drafts/{draft['draft_id']}/config",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "description": "second edit against the old revision",
        },
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["current_revision_id"] == first.json()["current"]["revision_id"]


async def test_patch_refuses_unknown_fields(client, users) -> None:
    draft = await _new_draft(client, users)
    response = await client.patch(
        f"/drafts/{draft['draft_id']}/config",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            # Identity is enforced by the file-write path; the form schema
            # refuses it outright rather than letting it reach enforcement.
            "name": "acme/renamed",
        },
    )
    assert response.status_code == 422, response.text


async def test_patch_is_invisible_to_other_contributors(client, users) -> None:
    draft = await _new_draft(client, users)
    response = await client.patch(
        f"/drafts/{draft['draft_id']}/config",
        headers=as_user(users["reviewer"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "description": "not yours",
        },
    )
    assert response.status_code == 404, response.text
