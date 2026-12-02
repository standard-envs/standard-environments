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
