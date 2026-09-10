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


async def test_tree_returns_paths_sizes_digests_and_modes(client, published) -> None:
    """The four columns the frontend's file tree renders, from the manifest."""
    response = await client.get(
        f"/tasks/{published.task_id}/tree", headers=as_user(STRANGER)
    )
    assert response.status_code == 200, response.text
    body = response.json()

    by_path = {entry["path"]: entry for entry in body["entries"]}
    assert set(by_path) == {"instruction.md", "task.toml", "tests", "tests/run.sh"}

    instruction = by_path["instruction.md"]
    assert instruction["directory"] is False
    assert instruction["size_bytes"] == len(b"Do the thing.\n")
    assert instruction["digest"] == digest_bytes(b"Do the thing.\n")
    assert instruction["mode"] == "0644"

    # `mode` is the field the draft analogue never promoted, and the reason
    # this endpoint is not just the draft route pointed at a task.
    assert by_path["tests/run.sh"]["mode"] == "0755"

    directory = by_path["tests"]
    assert directory["directory"] is True
    assert directory["digest"] is None
    assert directory["size_bytes"] is None
    # A directory carries no file metadata by construction -- the encoder
    # refuses one that does -- so this null is the manifest's answer, not a
    # value the projection dropped.
    assert directory["mode"] is None


async def test_file_returns_selected_verified_text_without_materialising_bundle(
    client, published
) -> None:
    response = await client.get(
        f"/tasks/{published.task_id}/file",
        params={"path": "instruction.md"},
        headers=as_user(STRANGER),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "path": "instruction.md",
        "content": "Do the thing.\n",
        "digest": digest_bytes(b"Do the thing.\n"),
        "size_bytes": len(b"Do the thing.\n"),
        "mode": "0644",
    }


async def test_file_refuses_directories_and_unknown_paths(client, published) -> None:
    directory = await client.get(
        f"/tasks/{published.task_id}/file",
        params={"path": "tests"},
        headers=as_user(AUTHOR),
    )
    assert directory.status_code == 415, directory.text
    assert "directory" in directory.json()["detail"]

    missing = await client.get(
        f"/tasks/{published.task_id}/file",
        params={"path": "solution/absent.py"},
        headers=as_user(AUTHOR),
    )
    assert missing.status_code == 404, missing.text


async def test_file_preserves_task_visibility_before_reading_content(
    client, session, users, bundle_storage, tmp_path
) -> None:
    private = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=AUTHOR,
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        name="private-preview",
    )
    response = await client.get(
        f"/tasks/{private.task_id}/file",
        params={"path": "instruction.md"},
        headers=as_user(STRANGER),
    )
    assert response.status_code == 404, response.text


async def test_tree_is_sorted_and_paginates(client, published) -> None:
    """Paging over an unsorted sequence drops and repeats, so it is sorted."""
    full = (
        await client.get(f"/tasks/{published.task_id}/tree", headers=as_user(AUTHOR))
    ).json()
    paths = [entry["path"] for entry in full["entries"]]
    assert paths == sorted(paths)
    assert full["total"] == 4
    assert full["limit"] == 250 and full["offset"] == 0

    window = (
        await client.get(
            f"/tasks/{published.task_id}/tree?limit=2&offset=1", headers=as_user(AUTHOR)
        )
    ).json()
    assert window["total"] == 4, "total is the whole tree, not the page"
    assert window["limit"] == 2 and window["offset"] == 1
    assert [entry["path"] for entry in window["entries"]] == paths[1:3]


async def test_tree_matches_the_draft_tree_shape(client, published) -> None:
    """Same envelope as `GET /authoring/drafts/{id}/tree`, plus `mode`.

    Asserted structurally rather than by eye: the frontend parses one schema
    for both surfaces, so a renamed field here is a break there.
    """
    body = (
        await client.get(f"/tasks/{published.task_id}/tree", headers=as_user(AUTHOR))
    ).json()
    assert set(body) == {"entries", "total", "limit", "offset"}
    assert set(body["entries"][0]) == {
        "path",
        "directory",
        "digest",
        "size_bytes",
        "mode",
    }


async def test_tree_needs_no_draft_and_writes_nothing(
    client, session, published
) -> None:
    """A read-only identity gets the tree, and no draft appears.

    This is the property the endpoint exists for. `loadAuthoringWorkspace`
    reaches a published task's contents by forking it into a draft, which is a
    write; a corpus browser must not need one.
    """
    drafts = sa.select(sa.func.count()).select_from(TaskDraft)

    before = await session.scalar(drafts)
    response = await client.get(
        f"/tasks/{published.task_id}/tree", headers=as_user(STRANGER)
    )
    assert response.status_code == 200, response.text
    assert await session.scalar(drafts) == before == 0


async def test_tree_of_an_invisible_task_is_404(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """404, not 403: a stranger must not learn the task exists.

    Same rule and the same reason as `GET /tasks/{task_id}` -- and it is
    applied before any storage read, so an invisible task's manifest is never
    fetched at all.
    """
    private = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=AUTHOR,
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        name="secret",
    )
    response = await client.get(
        f"/tasks/{private.task_id}/tree", headers=as_user(STRANGER)
    )
    assert response.status_code == 404, response.text

    # Its author still reads it, so the 404 is a visibility rule rather than a
    # broken route.
    owner = await client.get(f"/tasks/{private.task_id}/tree", headers=as_user(AUTHOR))
    assert owner.status_code == 200, owner.text


async def test_tree_of_an_unknown_task_is_404(client, users) -> None:
    response = await client.get(f"/tasks/{uuid4()}/tree", headers=as_user(AUTHOR))
    assert response.status_code == 404, response.text


async def test_tree_of_a_task_with_no_bundle_is_409(client, session, users) -> None:
    """Indexed but never uploaded: the task is real, so 404 would lie.

    409 rather than 404 matters concretely. A client that reads 404 as "this
    route is not deployed" -- which the frontend does while the endpoint rolls
    out -- would otherwise report a whole missing feature on meeting one task
    whose bundle is absent.
    """
    task = Task(
        org="acme",
        name="unbundled",
        version=1,
        digest="sha256:" + hashlib.sha256(b"unbundled").hexdigest(),
        archive_digest=None,
        contributor_id=AUTHOR,
        title="Unbundled",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    session.add(task)
    await session.flush()

    response = await client.get(f"/tasks/{task.task_id}/tree", headers=as_user(AUTHOR))
    assert response.status_code == 409, response.text
    assert "absent" in response.json()["detail"]


async def test_tree_of_a_tarball_bundle_is_409(
    client, session, users, bundle_storage, tmp_path
) -> None:
    """`archive_digest` is an address, not a format.

    `services.gate` documents the store as holding either a tarball (`put_dir`)
    or a layer manifest under this column. A tarball has no tree to page
    through without extracting it, so this refuses rather than falling back to
    the expensive path -- which would look like a hang, not an answer.
    """
    stored = await bundle_storage.put_dir(_write_bundle(tmp_path / "tarred"))
    task = Task(
        org="acme",
        name="tarred",
        version=1,
        digest="sha256:" + hashlib.sha256(b"tarred").hexdigest(),
        archive_digest=stored.digest,
        contributor_id=AUTHOR,
        title="Tarred",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    session.add(task)
    await session.flush()

    response = await client.get(f"/tasks/{task.task_id}/tree", headers=as_user(AUTHOR))
    assert response.status_code == 409, response.text
    assert "layer manifest" in response.json()["detail"]


async def test_tree_rejects_an_oversized_page(client, published) -> None:
    """The same ceiling the draft tree pages under, not a second number."""
    from ge_api.routers.authoring import MAX_TREE_PAGE

    response = await client.get(
        f"/tasks/{published.task_id}/tree?limit={MAX_TREE_PAGE + 1}",
        headers=as_user(AUTHOR),
    )
    assert response.status_code == 422, response.text


async def test_tree_stays_out_of_shared_caches(client, published) -> None:
    """R0: one URL, two principals, two answers -- so no shared cache holds it."""
    response = await client.get(
        f"/tasks/{published.task_id}/tree", headers=as_user(AUTHOR)
    )
    cache_control = response.headers["cache-control"].casefold()
    assert "private" in cache_control and "no-store" in cache_control
    assert "x-dev-user" in response.headers["vary"].casefold()
