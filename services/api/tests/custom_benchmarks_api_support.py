"""Helpers for tests of owner-only custom benchmarks."""

from __future__ import annotations

from uuid import uuid4

from ge_api.db.tables import Task
from ge_api.testing import as_user
from ge_core.models.review import ReviewState

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"

BODY = {
    "name": "My agents benchmark",
    "description": "Forks I am tuning",
    "domain_keys": ["software_computing", "business_operations"],
    "capability_keys": ["coding_software_maintenance"],
    "environment_keys": ["terminal_shell"],
    "tags": ["tuning", " tuning ", ""],
}


async def _create(client, body=None, user=OWNER):
    """Create a benchmark over the API and return its body; anything but 201 fails."""
    response = await client.post(
        "/custom-benchmarks", json=body or BODY, headers=as_user(user)
    )
    assert response.status_code == 201, response.text
    return response.json()


def _runnable(tasks: list[Task]) -> list[Task]:
    """Give *tasks* a stored bundle and an accepted review, so each reads runnable."""
    for task in tasks:
        task.archive_digest = "sha256:" + uuid4().hex + uuid4().hex
        task.state = ReviewState.ACCEPTED
    return tasks
