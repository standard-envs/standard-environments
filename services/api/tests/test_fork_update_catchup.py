"""Updating a fork whose merge is already its own files: it catches up without a new
version, taking the origin's modes onto that version where only they differ."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from fork_origin_support import ADMIN, FORKER, _fork_into_benchmark
from test_fork_update import (
    DOCKERFILE,
    FIXED_DOCKERFILE,
    _edit,
    _files,
    _line_versions,
    _origin,
    _path,
    _save,
    _update,
)

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    ForkCatchup,
    Task,
    TaskDraft,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.fork_updates import holds_origin_files
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, as_user, write_bundle
from ge_core.bundle import bundle_entries, read_bundle_files
from ge_core.layer_manifest import CONTENT_TYPE, LEGACY_VERSION, _encode
from ge_core.ports.identity import Principal, Role

TEST_SH = "tests/test.sh"
FIXED_TEST_SH = (SHARED_TASK_BUNDLE_DIR / TEST_SH).read_text() + "true\n"
SOLVE_SH = "solution/solve.sh"
TASK_TOML = "task.toml"
NOTES = "NOTES.md"
SCRIPTS = (TEST_SH, SOLVE_SH)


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
    assert caught.archive_digest is not None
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


async def _modes(storage, task: Task) -> dict[str, int | None]:
    """Each file's stored mode in *task*'s manifest, by path."""
    assert task.archive_digest is not None
    return {
        entry.path: entry.mode
        for entry in await bundle_entries(storage, task.archive_digest)
        if not entry.directory
    }


async def _current(session, client, task_id: str, versions: int = 2) -> Task:
    """The version *task_id* as stored now, checked to follow origin v2 with its line
    still holding *versions* versions."""
    read = await client.get(f"/tasks/{task_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"] == {
        "version": 2,
        "latest_version": None,
        "can_update": False,
    }
    assert await _line_versions(session, task_id) == versions
    task = await session.get(Task, UUID(task_id))
    assert task is not None
    await session.refresh(task)
    return task


async def test_a_kept_copy_differing_from_the_origin_only_in_mode_keeps_its_mode(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A saved edit with the origin's later bytes but not its executable bit: keeping
    that copy keeps its own mode, and the same version now follows the origin."""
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

    kept = await _update(client, edited_id, keep_fork=[TEST_SH])

    assert kept.status_code == 200, kept.text
    assert kept.json()["task_id"] == edited_id
    edited = await _current(session, client, edited_id)
    assert (await _modes(bundle_storage, edited))[TEST_SH] == 0o644


async def test_an_origin_only_mode_change_reaches_the_forks_own_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An executable bit the origin set on a file the fork never touched reaches the
    fork's head without a new version, which then follows the newer origin version."""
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

    applied = await _update(client, edited_id)

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == edited_id
    edited = await _current(session, client, edited_id)
    assert (await _modes(bundle_storage, edited))[TEST_SH] == 0o755


async def test_an_origin_change_to_a_file_the_digest_skips_reaches_the_forks_version(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """NOTES.md lies outside the hashed files, so the merge keeps the task digest; the
    update still writes the origin's new NOTES.md onto the fork's own version."""
    origin = await _origin(
        session, bundle_storage, tmp_path / "v1", {NOTES: "First notes.\n"}
    )
    fork_id, _ = await _fork_into_benchmark(client, origin)
    edited_id = await _save(
        client, await _edit(client, fork_id, "instruction.md", "Shared wording.\n")
    )
    edited = await session.get(Task, UUID(edited_id))
    assert edited is not None
    await session.refresh(edited)
    before = (edited.digest, edited.archive_digest)
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"instruction.md": "Shared wording.\n", NOTES: "Revised notes.\n"},
    )

    applied = await _update(client, edited_id)

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == edited_id
    head = await _current(session, client, edited_id)
    assert head.digest == before[0] and head.archive_digest != before[1]
    assert head.archive_digest is not None
    notes = await read_bundle_files(bundle_storage, head.archive_digest, [NOTES])
    assert notes == {NOTES: b"Revised notes.\n"}


async def test_an_in_place_update_reaches_only_a_fork_its_files_judge_edited(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An Update that writes a benchmark member's files in place finds it already edited
    from its origin, so the builder's file verdict on it is false before and after."""
    origin = await _origin(
        session, bundle_storage, tmp_path / "v1", {NOTES: "First notes.\n"}
    )
    fork_id, _ = await _fork_into_benchmark(client, origin)
    edited_id = await _save(
        client, await _edit(client, fork_id, "instruction.md", "Shared wording.\n")
    )
    edited = await session.get(Task, UUID(edited_id))
    assert edited is not None
    await session.refresh(edited)
    owner = Principal(user_id=FORKER, role=Role.CONTRIBUTOR)
    stored = (edited.digest, edited.archive_digest)
    before = await holds_origin_files(session, owner, bundle_storage, edited)
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"instruction.md": "Shared wording.\n", NOTES: "Revised notes.\n"},
    )

    applied = await _update(client, edited_id)

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == edited_id
    head = await _current(session, client, edited_id)
    assert head.digest == stored[0] and head.archive_digest != stored[1]
    after = await holds_origin_files(session, owner, bundle_storage, head)
    assert before is False
    assert after is False


@pytest.mark.parametrize(
    ("owner", "state", "refused"),
    [
        (FORKER, ("published",), True),
        (FORKER, ("published", "archived"), True),
        (FORKER, ("archived",), True),
        (FORKER, ("deleting",), True),
        (ADMIN, ("published",), False),
        (ADMIN, ("published", "archived"), True),
        (ADMIN, ("deleting",), True),
    ],
)
async def test_a_benchmark_a_save_leaves_on_a_version_keeps_it_through_an_update(
    session,
    client,
    users,
    bundle_storage,
    tmp_path: Path,
    owner: str,
    state: tuple[str, ...],
    refused: bool,
) -> None:
    """A benchmark a save leaves on the version (repoint_members) keeps its files, so
    the update is refused; members are their owner's versions, so it is the caller's."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin, user=owner)
    draft = await _edit(client, fork_id, "instruction.md", "Shared wording.\n", owner)
    edited_id = await _save(client, draft, user=owner)
    assert await _member_ids(session, benchmark_id) == [UUID(edited_id)]
    benchmark = await session.get(CustomBenchmark, UUID(benchmark_id))
    assert benchmark is not None
    now = datetime.now(UTC)
    if "published" in state:
        benchmark.visibility, benchmark.published_at = "public", now
    if "archived" in state:
        benchmark.archived_at = now
    if "deleting" in state:
        benchmark.deletion_started_at = now
    await session.commit()
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"instruction.md": "Shared wording.\n"},
        executable=(TEST_SH,),
    )

    applied = await _update(client, edited_id, user=owner)

    edited = await session.get(Task, UUID(edited_id))
    assert edited is not None
    await session.refresh(edited)
    mode = (await _modes(bundle_storage, edited))[TEST_SH]
    if refused:
        assert applied.status_code == 409, applied.text
        assert applied.json()["detail"] == (
            'the benchmark "Tuning set" keeps this version, so this update cannot '
            "change its files in place"
        )
        assert mode == 0o644
    else:
        assert applied.status_code == 200, applied.text
        assert applied.json()["task_id"] == edited_id
        assert mode == 0o755


async def _pushed_at_0644(session, client, storage, root: Path) -> Task:
    """A fork of an origin whose scripts are 0755, pushed with origin v2's test.sh fix
    and every file at 0644, as the forks in production were; returns that version."""
    origin = await _origin(session, storage, root / "v1", executable=SCRIPTS)
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    pushed = await _push(
        session, storage, root / "push", fork.qualified_name, {TEST_SH: FIXED_TEST_SH}
    )
    assert set((await _modes(storage, pushed)).values()) == {0o644}
    return pushed


async def test_a_pushed_fork_that_dropped_its_scripts_modes_takes_the_origins(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Both the both-changed test.sh and the fork-only solve.sh take the origin's 0755
    on the same version, and a clean draft moves with it so its next edit saves."""
    pushed = await _pushed_at_0644(session, client, bundle_storage, tmp_path)
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {TEST_SH: FIXED_TEST_SH},
        executable=SCRIPTS,
    )
    pushed_id = str(pushed.task_id)
    plan = await client.get(_path(pushed_id), headers=as_user(FORKER))
    assert {"path": TEST_SH, "source": "conflict"} in plan.json()["files"]
    assert {"path": SOLVE_SH, "source": "fork"} in plan.json()["files"]
    opened = await client.post(f"/tasks/{pushed_id}/drafts", headers=as_user(FORKER))
    assert opened.status_code == 200, opened.text

    applied = await _update(client, pushed_id)

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == pushed_id
    head = await _current(session, client, pushed_id)
    modes = await _modes(bundle_storage, head)
    assert (modes[TEST_SH], modes[SOLVE_SH]) == (0o755, 0o755)
    draft = await _edit(client, pushed_id, "instruction.md", "Next.\n")
    assert draft["draft_id"] == opened.json()["draft_id"]
    saved = await session.get(Task, UUID(await _save(client, draft)))
    assert saved is not None and saved.version == 3
    assert (await _modes(bundle_storage, saved))[SOLVE_SH] == 0o755


async def test_a_version_saved_from_a_draft_over_a_0644_push_takes_the_origins_modes(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A version saved from a draft keeps its revision's Harbor content, so the update
    writes the origin's 0755 onto it with no new version, as for a pushed one."""
    pushed = await _pushed_at_0644(session, client, bundle_storage, tmp_path)
    saved_id = await _save(
        client,
        await _edit(
            client, str(pushed.task_id), "instruction.md", "The fork's own wording.\n"
        ),
    )
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {TEST_SH: FIXED_TEST_SH},
        executable=SCRIPTS,
    )

    applied = await _update(client, saved_id)

    assert applied.status_code == 200, applied.text
    assert applied.json()["task_id"] == saved_id
    head = await _current(session, client, saved_id, versions=3)
    assert head.source_draft_revision_id is not None
    modes = await _modes(bundle_storage, head)
    assert (modes[TEST_SH], modes[SOLVE_SH]) == (0o755, 0o755)


async def test_a_new_version_takes_the_origins_mode_where_it_has_the_origins_bytes(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """When the update makes a version, solve.sh with the origin's bytes takes its mode
    as well, leaving no file of the owner's, so the version takes the origin's state."""
    pushed = await _pushed_at_0644(session, client, bundle_storage, tmp_path)
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {TEST_SH: FIXED_TEST_SH, DOCKERFILE: FIXED_DOCKERFILE},
        executable=SCRIPTS,
    )

    applied = await _update(client, str(pushed.task_id))

    assert applied.status_code == 201, applied.text
    new = await session.get(Task, UUID(applied.json()["task_id"]))
    assert new is not None and new.version == 3
    modes = await _modes(bundle_storage, new)
    assert (modes[TEST_SH], modes[SOLVE_SH]) == (0o755, 0o755)
    assert applied.json()["state"] == "accepted"


async def test_a_kept_mode_only_conflict_keeps_the_forks_mode_and_makes_a_draft(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Keeping test.sh, which differs from the origin's only in mode, keeps 0644 and is
    the owner's edit, so the version is a draft; the unkept solve.sh takes 0755."""
    pushed = await _pushed_at_0644(session, client, bundle_storage, tmp_path)
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {TEST_SH: FIXED_TEST_SH, DOCKERFILE: FIXED_DOCKERFILE},
        executable=SCRIPTS,
    )

    applied = await _update(client, str(pushed.task_id), keep_fork=[TEST_SH])

    assert applied.status_code == 201, applied.text
    new = await session.get(Task, UUID(applied.json()["task_id"]))
    assert new is not None and new.version == 3
    modes = await _modes(bundle_storage, new)
    assert (modes[TEST_SH], modes[SOLVE_SH]) == (0o644, 0o755)
    assert applied.json()["state"] == "draft"


async def test_a_renamed_task_toml_differing_only_in_mode_takes_the_origins_mode(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """task.toml is compared as it reads under the fork's name, so a 0644 copy of the
    origin's executable one takes 0755 and counts as no edit of the owner's."""
    executable = (*SCRIPTS, TASK_TOML)
    origin = await _origin(
        session, bundle_storage, tmp_path / "v1", executable=executable
    )
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    pushed = await _push(
        session,
        bundle_storage,
        tmp_path / "push",
        fork.qualified_name,
        {TEST_SH: FIXED_TEST_SH},
    )
    assert (await _modes(bundle_storage, pushed))[TASK_TOML] == 0o644
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {TEST_SH: FIXED_TEST_SH, DOCKERFILE: FIXED_DOCKERFILE},
        executable=executable,
    )

    applied = await _update(client, str(pushed.task_id))

    assert applied.status_code == 201, applied.text
    new = await session.get(Task, UUID(applied.json()["task_id"]))
    assert new is not None
    assert (await _modes(bundle_storage, new))[TASK_TOML] == 0o755
    assert applied.json()["state"] == "accepted"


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
