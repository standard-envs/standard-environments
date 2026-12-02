"""`GET /tasks/{task_id}/tree` -- a published task's contents, without forking.

The gap this closes: reading a benchmark task's file tree previously meant
`POST /authoring/tasks/{id}/drafts` first, which is a *write* and therefore
unavailable to any identity that may only read. Browsing the corpus should not
require the ability to author it.

The manifest under test is built by the real store (`put_dir_layered` over a
real directory) rather than hand-encoded. A hand-written manifest would let
these pass against bytes the store would never produce -- and the whole claim
of the endpoint is that it reads what the publisher wrote.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, TaskDraft
from ge_api.testing import as_user
from ge_core.layer_manifest import digest_bytes
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility

AUTHOR = "dev-contributor"
STRANGER = "dev-reviewer"


def _write_bundle(root: Path) -> Path:
    """A small tree with a directory, a plain file, and an executable one.

    All three shapes on purpose: a directory entry must come back with null
    metadata, `0644` and `0755` are the only two modes the manifest admits, and
    `mode` is the single field the draft tree never promoted.
    """
    root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text('name = "acme/widget"\n')
    (root / "instruction.md").write_text("Do the thing.\n")
    tests = root / "tests"
    tests.mkdir()
    runner = tests / "run.sh"
    runner.write_text("#!/bin/sh\nexit 0\n")
    runner.chmod(0o755)
    return root


async def _published_task(
    session: AsyncSession,
    storage,
    tmp_path: Path,
    *,
    contributor_id: str = AUTHOR,
    visibility: TaskVisibility = TaskVisibility.BENCHMARK,
    provenance: TaskProvenance = TaskProvenance.BENCHMARK_REFERENCE,
    name: str = "widget",
) -> Task:
    """A task whose `archive_digest` addresses a real layer manifest.

    `archive_digest` is what the tree reads, and it is the same column the
    publisher writes `canonical_dataset_tasks.bundle_manifest_digest` into
    (`harbor_dataset_publish` asserts the two are equal), so a fixture that
    points it at a real manifest is pointing it where production does.
    """
    stored = await storage.put_dir_layered(_write_bundle(tmp_path / name))
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest="sha256:" + hashlib.sha256(name.encode()).hexdigest(),
        archive_digest=stored.digest,
        contributor_id=contributor_id,
        title="Widget",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=provenance,
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    await session.refresh(task)
    return task


@pytest.fixture
async def published(session, users, bundle_storage, tmp_path) -> Task:
    return await _published_task(session, bundle_storage, tmp_path)


























