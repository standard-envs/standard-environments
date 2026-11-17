"""Updating a fork whose merge is already its own files: it catches up without a new
version, unless the merge differs in a way no version can hold."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from test_fork_origin import FORKER, _fork_into_benchmark
from test_fork_update import (
    _edit,
    _files,
    _line_versions,
    _origin,
    _path,
    _save,
    _update,
)

from ge_api.db.tables import CustomBenchmarkTask, ForkCatchup, Task, TaskDraft
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, as_user, write_bundle
from ge_core.bundle import bundle_entries
from ge_core.layer_manifest import CONTENT_TYPE, LEGACY_VERSION, _encode
from ge_core.ports.identity import Principal, Role

TEST_SH = "tests/test.sh"
FIXED_TEST_SH = (SHARED_TASK_BUNDLE_DIR / TEST_SH).read_text() + "true\n"


async def test_keeping_every_conflict_records_the_fork_current_without_a_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Keeping the fork's side of every conflict leaves its content as it is: no new
    version, and the fork now follows the origin version it was compared with."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    edited_id = await _save(
        client,
        await _edit(client, fork_id, "instruction.md", "The fork's edit.\n"),
    )
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"instruction.md": "The origin's conflicting edit.\n"},
    )
    members_before = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id).where(
                CustomBenchmarkTask.benchmark_id == UUID(benchmark_id)
            )
        )
    )
    assert members_before == [UUID(edited_id)]

    applied = await _update(client, edited_id, keep_fork=["instruction.md"])

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == edited_id
    assert applied.json()["fork_origin"]["version"] == 2
    assert applied.json()["fork_origin"]["latest_version"] is None
    assert await _line_versions(session, edited_id) == 2
    fork = await session.get(Task, UUID(edited_id))
    assert fork is not None
    assert fork.superseded_by_task_id is None
    members_after = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id).where(
                CustomBenchmarkTask.benchmark_id == UUID(benchmark_id)
            )
        )
    )
    assert members_after == members_before


async def _also(client, draft: dict, path: str, content: str) -> dict:
    """FORKER writes *content* at *path* in the open *draft* too, without saving."""
    written = await client.put(
        f"/drafts/{draft['draft_id']}/files/{path}",
        json={
            "content": content,
            "expected_revision_id": draft["current"]["revision_id"],
        },
        headers=as_user(FORKER),
    )
    assert written.status_code == 200, written.text
    return written.json()


async def _caught_up(session, client, storage, root: Path) -> tuple[str, str, str]:
    """A fork whose saved edit made the origin v2's tests/test.sh change and its own
    instruction.md; returns the original fork, the edited version and the benchmark."""
    origin = await _origin(session, storage, root / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    draft = await _edit(client, fork_id, TEST_SH, FIXED_TEST_SH)
    draft = await _also(client, draft, "instruction.md", "The fork's own wording.\n")
    edited_id = await _save(client, draft)
    await _origin(session, storage, root / "v2", {TEST_SH: FIXED_TEST_SH})
    return fork_id, edited_id, benchmark_id


async def test_a_fork_already_holding_the_origins_changes_updates_without_a_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Both lines saved the same edit, so the merge is the fork's own content: Update
    records that it follows the newer origin, and the chip and Update all clear."""
    fork_id, edited_id, benchmark_id = await _caught_up(
        session, client, bundle_storage, tmp_path
    )
    path = f"/custom-benchmarks/{benchmark_id}/behind-forks"
    before = await client.get(path, headers=as_user(FORKER))
    assert [item["task_id"] for item in before.json()["items"]] == [edited_id]

    applied = await _update(client, edited_id)

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == edited_id
    assert await _line_versions(session, edited_id) == 2
    read = await client.get(f"/tasks/{edited_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"] == {
        "version": 2,
        "latest_version": None,
        "can_update": False,
    }
    after = await client.get(path, headers=as_user(FORKER))
    assert after.json()["items"] == []
    summary = await client.get(f"{path}/summary", headers=as_user(FORKER))
    assert summary.json() == {"has_updates": False}
    preview = await client.get(_path(edited_id), headers=as_user(FORKER))
    assert preview.status_code == 409, preview.text
    assert "current with its origin" in preview.json()["detail"]
    # The version saved before the edit does not hold the origin's change.
    older = await client.get(f"/tasks/{fork_id}", headers=as_user(FORKER))
    assert older.json()["fork_origin"]["latest_version"] == 2


async def test_a_save_after_catching_up_stays_current(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The owner's next save keeps the fork's lineage, so it keeps following the origin
    version the update recorded."""
    _, edited_id, _ = await _caught_up(session, client, bundle_storage, tmp_path)
    applied = await _update(client, edited_id)
    assert applied.status_code == 200, applied.text

    next_id = await _save(
        client, await _edit(client, edited_id, "instruction.md", "Reworded again.\n")
    )

    read = await client.get(f"/tasks/{next_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"]["version"] == 2
    assert read.json()["fork_origin"]["latest_version"] is None


async def test_a_push_after_catching_up_stays_current(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A push onto the fork's line copies its lineage too, so it keeps following the
    origin version the update recorded."""
    _, edited_id, _ = await _caught_up(session, client, bundle_storage, tmp_path)
    applied = await _update(client, edited_id)
    assert applied.status_code == 200, applied.text
    head = await session.get(Task, UUID(edited_id))
    assert head is not None
    root = write_bundle(tmp_path / "push", name=head.qualified_name)
    (root / TEST_SH).write_text(FIXED_TEST_SH)
    (root / "instruction.md").write_text("Pushed from the command line.\n")

    pushed = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=FORKER, role=Role.CONTRIBUTOR),
            root,
            layered=True,
        )
    ).task

    assert pushed.version == head.version + 1
    read = await client.get(f"/tasks/{pushed.task_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"]["version"] == 2
    assert read.json()["fork_origin"]["latest_version"] is None


async def _push(session, storage, root: Path, name: str, files: dict[str, str]) -> Task:
    """FORKER pushes the corpus bundle under *name*, with *files* written over it."""
    write_bundle(root, name=name)
    for path, content in files.items():
        (root / path).write_text(content)
    return (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=FORKER, role=Role.CONTRIBUTOR),
            root,
            layered=True,
        )
    ).task


async def test_a_second_update_converging_on_the_forks_files_follows_the_later_origin(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The same version catching up again moves its catch-up to the later origin, so the
    fork follows origin v3 and still has no new version."""
    _, edited_id, _ = await _caught_up(session, client, bundle_storage, tmp_path)
    applied = await _update(client, edited_id)
    assert applied.status_code == 200, applied.text
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v3",
        {TEST_SH: FIXED_TEST_SH, "instruction.md": "The fork's own wording.\n"},
    )

    again = await _update(client, edited_id, to_version=3)

    assert again.status_code == 200, again.text
    assert again.json()["task_id"] == edited_id
    assert await _line_versions(session, edited_id) == 2
    read = await client.get(f"/tasks/{edited_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"] == {
        "version": 3,
        "latest_version": None,
        "can_update": False,
    }


async def test_a_version_reusing_a_deleted_caught_up_heads_number_stays_behind(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Deleting the caught-up head drops its catch-up, so a later push that reuses its
    version number shows behind and merges from the origin version it forked from."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    caught = await _push(
        session,
        bundle_storage,
        tmp_path / "caught",
        fork.qualified_name,
        {TEST_SH: FIXED_TEST_SH, "instruction.md": "The fork's own wording.\n"},
    )
    await _origin(session, bundle_storage, tmp_path / "v2", {TEST_SH: FIXED_TEST_SH})
    applied = await _update(client, str(caught.task_id))
    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == str(caught.task_id)
    preview = await client.post(
        f"/tasks/{caught.task_id}/delete/preview", headers=as_user(FORKER)
    )
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        f"/tasks/{caught.task_id}/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(FORKER),
    )
    assert deleted.status_code == 200, deleted.text

    pushed = await _push(
        session,
        bundle_storage,
        tmp_path / "push",
        fork.qualified_name,
        {"instruction.md": "A different edit, without the origin's.\n"},
    )

    assert pushed.version == caught.version == 2
    read = await client.get(f"/tasks/{pushed.task_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"] == {
        "version": 1,
        "latest_version": 2,
        "can_update": True,
    }
    plan = await client.get(_path(str(pushed.task_id)), headers=as_user(FORKER))
    assert plan.status_code == 200, plan.text
    assert plan.json()["from_version"] == 1
    assert {"path": TEST_SH, "source": "origin"} in plan.json()["files"]


async def test_deleting_an_older_version_keeps_the_catch_up_a_later_version_follows(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Catch up at v2, keep v3, delete v1: the catch-up is at or below the surviving
    head, so v3 still follows the origin version v2 caught up to."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    edits = {TEST_SH: FIXED_TEST_SH, "instruction.md": "The fork's own wording.\n"}
    caught = await _push(
        session, bundle_storage, tmp_path / "caught", fork.qualified_name, edits
    )
    await _origin(session, bundle_storage, tmp_path / "v2", {TEST_SH: FIXED_TEST_SH})
    applied = await _update(client, str(caught.task_id))
    assert applied.status_code == 200, applied.text
    kept = await _push(
        session,
        bundle_storage,
        tmp_path / "kept",
        fork.qualified_name,
        {**edits, "instruction.md": "A later wording.\n"},
    )
    assert (caught.version, kept.version) == (2, 3)
    preview = await client.post(
        f"/tasks/{fork_id}/delete/preview", headers=as_user(FORKER)
    )
    assert preview.status_code == 200, preview.text
    deleted = await client.post(
        f"/tasks/{fork_id}/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(FORKER),
    )
    assert deleted.status_code == 200, deleted.text

    read = await client.get(f"/tasks/{kept.task_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"] == {
        "version": 2,
        "latest_version": None,
        "can_update": False,
    }
    assert list(await session.scalars(sa.select(ForkCatchup.from_version))) == [2]


async def test_a_fork_stored_with_a_version_2_manifest_catches_up_without_a_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork stored in the older manifest format, whose merge is its own files, catches
    up: the merge is stored as version 3, but its entries are the fork's."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    caught = await _push(
        session,
        bundle_storage,
        tmp_path / "caught",
        fork.qualified_name,
        {TEST_SH: FIXED_TEST_SH, "instruction.md": "The fork's own wording.\n"},
    )
    entries = await bundle_entries(bundle_storage, caught.archive_digest)
    legacy = await bundle_storage.put_bytes(
        _encode(entries, version=LEGACY_VERSION), content_type=CONTENT_TYPE
    )
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == caught.task_id)
        .values(archive_digest=legacy.digest)
    )
    await session.commit()
    await _origin(session, bundle_storage, tmp_path / "v2", {TEST_SH: FIXED_TEST_SH})

    applied = await _update(client, str(caught.task_id))

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == str(caught.task_id)
    assert await _line_versions(session, str(caught.task_id)) == 2
    read = await client.get(f"/tasks/{caught.task_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"] == {
        "version": 2,
        "latest_version": None,
        "can_update": False,
    }


async def test_a_merge_that_differs_only_in_a_kept_files_mode_is_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The task digest ignores modes, so a merge whose only difference from the fork is
    the origin's executable bit is no catch-up; keeping the fork's copy follows it."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    edited_id = await _save(
        client, await _edit(client, fork_id, TEST_SH, FIXED_TEST_SH)
    )
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {TEST_SH: FIXED_TEST_SH},
        executable=(TEST_SH,),
    )
    plan = await client.get(_path(edited_id), headers=as_user(FORKER))
    assert {"path": TEST_SH, "source": "conflict"} in plan.json()["files"]

    refused = await _update(client, edited_id)

    assert refused.status_code == 409, refused.text
    assert TEST_SH in refused.json()["detail"]
    assert "keep your copy" in refused.json()["detail"]
    assert await _line_versions(session, edited_id) == 2
    read = await client.get(f"/tasks/{edited_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"]["latest_version"] == 2
    kept = await _update(client, edited_id, keep_fork=[TEST_SH])
    assert kept.status_code == 200, kept.text
    assert kept.json()["task_id"] == edited_id


async def test_a_merge_that_differs_only_in_an_origin_mode_change_is_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An origin-only executable bit on a file the fork never touched is refused too,
    with no keep to offer, since only a file both sides changed can keep its copy."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    edited_id = await _save(
        client, await _edit(client, fork_id, "instruction.md", "Shared wording.\n")
    )
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"instruction.md": "Shared wording.\n"},
        executable=(TEST_SH,),
    )

    refused = await _update(client, edited_id)

    assert refused.status_code == 409, refused.text
    assert TEST_SH in refused.json()["detail"]
    assert "keep your copy" not in refused.json()["detail"]
    assert await _line_versions(session, edited_id) == 2


async def _member_ids(session, benchmark_id: str) -> list[UUID]:
    """The tasks the benchmark holds, in order."""
    return list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id)
            .where(CustomBenchmarkTask.benchmark_id == UUID(benchmark_id))
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )


async def test_a_merge_equal_to_an_older_version_of_the_line_is_still_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """When the origin's copy wins and the result is an earlier fork version, not the
    head, no version can hold it, so the update is refused and the fork stays behind."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    first_id = await _save(
        client, await _edit(client, fork_id, "instruction.md", "A\n")
    )
    draft = await _edit(client, first_id, "instruction.md", "B\n")
    head_id = await _save(client, draft)
    await _origin(session, bundle_storage, tmp_path / "v2", {"instruction.md": "A\n"})
    assert await _member_ids(session, benchmark_id) == [UUID(head_id)]

    refused = await _update(client, head_id)

    assert refused.status_code == 409, refused.text
    assert "already has exactly this content" in refused.json()["detail"]
    assert await _line_versions(session, head_id) == 3
    assert await _member_ids(session, benchmark_id) == [UUID(head_id)]
    kept = await session.get(TaskDraft, UUID(draft["draft_id"]))
    assert kept is not None
    await session.refresh(kept)
    assert kept.current_revision_id == UUID(draft["current"]["revision_id"])
    read = await client.get(f"/tasks/{head_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"]["latest_version"] == 2


async def test_the_next_update_after_catching_up_merges_from_the_followed_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A change the origin's v3 makes over the v2 the fork already holds is the origin's
    alone, not a conflict with the fork's copy of v2."""
    _, edited_id, _ = await _caught_up(session, client, bundle_storage, tmp_path)
    applied = await _update(client, edited_id)
    assert applied.status_code == 200, applied.text
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v3",
        {TEST_SH: FIXED_TEST_SH + "echo v3\n"},
    )

    plan = await client.get(_path(edited_id), headers=as_user(FORKER))

    assert plan.status_code == 200, plan.text
    assert plan.json()["from_version"] == 2
    assert plan.json()["to_version"] == 3
    assert {"path": TEST_SH, "source": "origin"} in plan.json()["files"]
    updated = await _update(client, edited_id, to_version=3)
    assert updated.status_code == 201, updated.text
    files = await _files(session, bundle_storage, updated.json()["task_id"])
    assert (
        files["instruction.md"]
        == (await _files(session, bundle_storage, edited_id))["instruction.md"]
    )
