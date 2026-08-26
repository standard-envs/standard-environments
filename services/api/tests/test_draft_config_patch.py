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


async def test_patch_refuses_while_apps_are_selected(client, users) -> None:
    """Same rule as the raw write path: app selection embeds a snapshot of the
    pre-selection task.toml, and edits over the generated content would be
    silently discarded when apps are deselected."""
    from ge_api.services.app_selection import APP_SELECTION_BASE_MARKER

    draft = await _new_draft(client, users)
    marked = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "content": "instruction",
        },
    )
    assert marked.status_code == 200
    # Plant the marker the way an app selection leaves it, via the service
    # layer (the raw endpoint refuses marker content by design).
    import ge_api.services.authoring as service_module

    original = service_module.read_draft_file

    async def marker_read(session, storage, principal, draft_id, raw_path):
        file = await original(session, storage, principal, draft_id, raw_path)
        return service_module.AuthoringFile(
            revision_id=file.revision_id,
            path=file.path,
            content=f"{APP_SELECTION_BASE_MARKER} c2NoZW1h\n{file.content}",
        )

    service_module.read_draft_file = marker_read
    try:
        response = await client.patch(
            f"/drafts/{draft['draft_id']}/config",
            headers=as_user(users["contributor"]),
            json={
                "expected_revision_id": marked.json()["current"]["revision_id"],
                "description": "should be refused",
            },
        )
    finally:
        service_module.read_draft_file = original
    assert response.status_code == 422, response.text
    assert "deselect apps" in response.json()["detail"]


async def test_patch_refuses_an_empty_allowlist(client, users) -> None:
    draft = await _new_draft(client, users)
    response = await client.patch(
        f"/drafts/{draft['draft_id']}/config",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "environment": {"network_mode": "allowlist"},
        },
    )
    assert response.status_code == 422, response.text
    assert "allowed host" in response.json()["detail"]


async def test_patch_with_no_changes_is_refused(client, users) -> None:
    draft = await _new_draft(client, users)
    response = await client.patch(
        f"/drafts/{draft['draft_id']}/config",
        headers=as_user(users["contributor"]),
        json={"expected_revision_id": draft["current"]["revision_id"]},
    )
    assert response.status_code == 422, response.text


def test_harbor_schema_validation_names_the_failing_key() -> None:
    """Every patched result is checked against Harbor's own TaskConfig before
    the write. The narrow patch schema currently cannot produce a value
    Harbor rejects (types match), so the guard is exercised directly: it
    must fail with a named location, the error an author can act on."""
    import pytest

    from ge_api.services.authoring import (
        AuthoringValidationError,
        _validate_against_harbor_schema,
    )

    with pytest.raises(AuthoringValidationError, match="environment.cpus"):
        _validate_against_harbor_schema(
            {"environment": {"cpus": "two"}},
        )
    # And the [ge] profile table, unknown to Harbor, must stay tolerated.
    _validate_against_harbor_schema({"ge": {"profile_version": "1"}})
