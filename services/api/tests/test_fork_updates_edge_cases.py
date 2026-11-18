"""An Update at its edges: a superseded version, the image each side binds, an edit both
sides made, and a version the owner may only view."""

from __future__ import annotations

import tomllib
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from test_fork_origin import FORKER, _fork_into_benchmark
from test_fork_update import (
    DOCKERFILE,
    FIXED_DOCKERFILE,
    _behind,
    _edit,
    _files,
    _line_versions,
    _open_by_view_grant_only,
    _origin,
    _path,
    _save,
    _update,
)

from ge_api.db.tables import EnvironmentImage, Task, TaskEnvironmentImage
from ge_api.services.task_tree import read_manifest, read_manifest_file
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, as_user
from ge_core.models.catalog import ImageDigestSource, ImageOrigin


async def test_an_update_of_a_superseded_version_is_refused_and_writes_nothing(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Only a line's newest version updates; an older one is refused, plan and apply."""
    fork_id, _, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    saved = await _save(
        client, await _edit(client, fork_id, "instruction.md", "Edited on the page.\n")
    )
    old = await session.get(Task, UUID(fork_id))
    assert old is not None
    await session.refresh(old)
    assert old.superseded_by_task_id == UUID(saved)

    shown = await client.get(_path(fork_id), headers=as_user(FORKER))
    refused = await _update(client, fork_id)

    for response in (shown, refused):
        assert response.status_code == 409, response.text
        assert "a newer version of this fork exists" in response.json()["detail"]
    assert await _line_versions(session, fork_id) == 2


IMAGES = ("python:3.12-slim", "debian:12-slim")


async def _image(session, reference: str, digit: str) -> EnvironmentImage:
    """The registry image *reference* names, as an import stores it."""
    name, tag = reference.split(":")
    image = EnvironmentImage(
        reference=reference,
        repository=f"us-docker.pkg.dev/ge/central/{name}",
        registry_host="us-docker.pkg.dev",
        tag=tag,
        resolved_digest="sha256:" + digit * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.IMPORTED,
    )
    session.add(image)
    await session.flush()
    return image


async def test_an_update_binds_each_image_from_the_origin_where_it_binds_it(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The new version names two images: it takes the newer origin version's row for the
    one that version binds, not the fork's row, and the fork's own for the other."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    newer = await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {DOCKERFILE: "FROM python:3.12-slim\nFROM debian:12-slim\n"},
    )
    origin_row, fork_row, forks_own = (
        await _image(session, IMAGES[0], "1"),
        await _image(session, IMAGES[0], "3"),
        await _image(session, IMAGES[1], "2"),
    )
    session.add_all(
        [
            TaskEnvironmentImage(task_id=newer.task_id, image_id=origin_row.image_id),
            TaskEnvironmentImage(task_id=UUID(fork_id), image_id=fork_row.image_id),
            TaskEnvironmentImage(task_id=UUID(fork_id), image_id=forks_own.image_id),
        ]
    )
    await session.flush()

    applied = await _update(client, fork_id)

    assert applied.status_code == 201, applied.text
    new = await session.get(Task, UUID(applied.json()["task_id"]))
    assert new is not None
    assert sorted(new.runtime_image_references or []) == sorted(IMAGES)
    bound = await session.scalars(
        sa.select(TaskEnvironmentImage.image_id).where(
            TaskEnvironmentImage.task_id == new.task_id
        )
    )
    assert set(bound) == {origin_row.image_id, forks_own.image_id}


async def test_both_sides_making_the_same_edit_is_no_conflict_and_no_owner_edit(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A file both versions changed the same way merges without a conflict and is not
    the owner's edit, so the new version is the origin's content and stays accepted."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    edited = await _save(
        client, await _edit(client, fork_id, "instruction.md", "Shared wording.\n")
    )
    newer = await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"instruction.md": "Shared wording.\n", DOCKERFILE: FIXED_DOCKERFILE},
    )

    plan = await client.get(_path(edited), headers=as_user(FORKER))
    assert plan.status_code == 200, plan.text
    assert plan.json()["files"] == [{"path": DOCKERFILE, "source": "origin"}]
    applied = await _update(client, edited)

    assert applied.status_code == 201, applied.text
    assert applied.json()["state"] == "accepted"
    files = await _files(session, bundle_storage, applied.json()["task_id"])
    origin_files = await _files(session, bundle_storage, newer.task_id)
    assert {path: digest for path, digest in files.items() if path != "task.toml"} == {
        path: digest for path, digest in origin_files.items() if path != "task.toml"
    }


async def test_an_origin_task_toml_change_beyond_its_name_lands_under_the_forks_name(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The new version takes the origin's task.toml with the fork's own name on it,
    not the origin's name and not the fork's older copy."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    corpus = (SHARED_TASK_BUNDLE_DIR / "task.toml").read_text()
    revised = corpus.replace("bookkeeping/q3-ledger-reconcile", "acme/widget").replace(
        'difficulty = "medium"', 'difficulty = "hard"'
    )
    await _origin(session, bundle_storage, tmp_path / "v2", {"task.toml": revised})

    applied = await _update(client, fork_id)

    assert applied.status_code == 201, applied.text
    fork = await session.get(Task, UUID(fork_id))
    new = await session.get(Task, UUID(applied.json()["task_id"]))
    assert fork is not None and new is not None and new.archive_digest is not None
    entries = await read_manifest(bundle_storage, new.archive_digest)
    text = (await read_manifest_file(bundle_storage, entries, "task.toml")).content
    parsed = tomllib.loads(text)
    assert parsed["task"]["name"] == fork.qualified_name
    assert parsed["metadata"]["difficulty"] == "hard"


async def test_behind_forks_and_its_summary_leave_out_a_version_the_owner_may_only_view(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An Update is offered only for a version the owner may copy, so one opened by a
    benchmark View grant alone leaves both the list and the summary."""
    fork_id, benchmark_id, _, newer = await _behind(
        session, client, bundle_storage, tmp_path
    )
    listed = f"/custom-benchmarks/{benchmark_id}/behind-forks"

    async def read(path: str) -> dict:
        """GET *path* as FORKER."""
        response = await client.get(path, headers=as_user(FORKER))
        assert response.status_code == 200, response.text
        return response.json()

    assert [item["task_id"] for item in (await read(listed))["items"]] == [fork_id]
    assert await read(f"{listed}/summary") == {"has_updates": True}

    await _open_by_view_grant_only(session, client, newer)

    assert (await read(listed))["items"] == []
    assert await read(f"{listed}/summary") == {"has_updates": False}
