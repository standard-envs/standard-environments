"""Prompt declaration reads refuse actual stored configuration corruption."""

import sqlalchemy as sa
from prompt_workspace_helpers import _linked, _listing
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.db.tables import Task
from ge_core.bundle import bundle_entries


async def test_listing_refuses_corrupt_task_configuration_bytes(
    client, session, users, repo, bundle_storage
):
    """A same-size corrupt CAS file becomes API409 without partial prompt paths."""
    benchmark, _ = await _linked(client, repo)
    before = await _listing(client, benchmark)
    assert before.status_code == 200, before.text
    task = await session.scalar(sa.select(Task).order_by(Task.task_id).limit(1))
    entry = next(
        entry
        for entry in await bundle_entries(bundle_storage, task.archive_digest)
        if entry.path == "task.toml"
    )
    path = bundle_storage._path_for(entry.digest)
    original = path.read_bytes()
    corrupt = bytes([original[0] ^ 1]) + original[1:]
    assert len(corrupt) == entry.size
    path.write_bytes(corrupt)
    refused = await _listing(client, benchmark)
    assert refused.status_code == 409, refused.text
    assert "task.toml" in refused.json()["detail"]
    assert "corrupt" in refused.json()["detail"]
    assert "tasks" not in refused.json()
    path.write_bytes(original)
    restored = await _listing(client, benchmark)
    assert restored.status_code == 200, restored.text
    assert restored.json()["tasks"] == before.json()["tasks"]
