"""Updating a fork to its origin's newer version: who may, which versions it reads, and
what the new version holds."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from taxonomy_support import label_task, task_labels
from test_fork_origin import ADMIN, FORKER, NEW_BENCHMARK, OWNER, _fork_into_benchmark
from test_run_groups_api_regrade import _fail, _keep_trial
from test_skill2env_fork_feedback import _accepted_parent

from ge_api.db.tables import (
    CustomBenchmarkTask,
    JobSubmission,
    RunGroupAttemptSlot,
    RunGroupTask,
    Skill2EnvTaskOrigin,
    Task,
    Trial,
    User,
)
from ge_api.services.authoring import manifest_entries_at
from ge_api.services.bundles import ingest_bundle
from ge_api.services.fork_updates import _complete_folders, merge_paths
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, as_user, write_bundle
from ge_core.bundle import bundle_entries
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.layer_manifest import CONTENT_TYPE, LEGACY_VERSION, LayerEntry, _encode
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

DOCKERFILE = "environment/Dockerfile"
FIXED_DOCKERFILE = (SHARED_TASK_BUNDLE_DIR / DOCKERFILE).read_text() + "RUN true\n"
TEST_SH = "tests/test.sh"
FIXED_TEST_SH = (SHARED_TASK_BUNDLE_DIR / TEST_SH).read_text() + "true\n"


def _path(fork_id: str) -> str:
    """The Update route for one fork."""
    return f"/forks/{fork_id}/update"


async def _origin(
    session,
    storage,
    root: Path,
    files: dict[str, str] | None = None,
    executable: tuple[str, ...] = (),
) -> Task:
    """One accepted version of `acme/widget` pushed by OWNER, with *files* written over
    the corpus bundle and the *executable* paths given mode 0755."""
    write_bundle(root, name="acme/widget")
    for path, content in (files or {}).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content)
    for path in executable:
        (root / path).chmod(0o755)
    task = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            root,
            layered=True,
        )
    ).task
    task.state = ReviewState.ACCEPTED
    await session.flush()
    return task


async def _edit(client, task_id: str, path: str, content: str) -> dict:
    """FORKER opens the task's draft and writes *content* at *path*, without saving."""
    opened = await client.post(f"/tasks/{task_id}/drafts", headers=as_user(FORKER))
    assert opened.status_code == 200, opened.text
    draft = opened.json()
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


async def _save(client, draft: dict) -> str:
    """Save *draft* as the fork's next private version; returns its id."""
    saved = await client.post(
        f"/drafts/{draft['draft_id']}/versions",
        json={"expected_revision_id": draft["current"]["revision_id"]},
        headers=as_user(FORKER),
    )
    assert saved.status_code == 201, saved.text
    return saved.json()["task_id"]


async def _update(client, fork_id: str, user: str = FORKER, **body):
    """POST an Update of *fork_id* as *user*, to origin v2 unless *body* names one."""
    return await client.post(
        _path(fork_id), json={"to_version": 2, **body}, headers=as_user(user)
    )


async def _files(session, storage, task_id: UUID | str) -> dict[str, str]:
    """Each file of a version, by path, as the digest its manifest stores."""
    task = await session.get(Task, UUID(str(task_id)))
    assert task is not None and task.archive_digest is not None
    return {
        entry.path: entry.digest
        for entry in await manifest_entries_at(storage, task.archive_digest)
        if not entry.directory
    }


async def _line_versions(session, fork_id: str) -> int:
    """How many versions the fork's line holds, so a refusal can show it wrote none."""
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None
    return await session.scalar(
        sa.select(sa.func.count())
        .select_from(Task)
        .where(Task.org == fork.org, Task.name == fork.name)
    )


async def _behind(session, client, storage, root: Path) -> tuple[str, str, Task, Task]:
    """A fork of origin v1, behind an accepted v2 that changes the Dockerfile; returns
    the fork, its benchmark and both origin versions."""
    origin = await _origin(session, storage, root / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    newer = await _origin(session, storage, root / "v2", {DOCKERFILE: FIXED_DOCKERFILE})
    return fork_id, benchmark_id, origin, newer


async def test_only_the_forks_owner_may_update_it(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A benchmark editor may read and privately save the fork, and an admin may read
    every task, but neither may see its update or apply it."""
    fork_id, benchmark_id, _, _ = await _behind(
        session, client, bundle_storage, tmp_path
    )
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(email="editor@example.com")
    )
    grant = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(FORKER),
        json={"email": "editor@example.com", "can_edit": True},
    )
    assert grant.status_code == 204, grant.text
    readable = await client.get(f"/tasks/{fork_id}", headers=as_user(OWNER))
    assert readable.status_code == 200, readable.text
    assert readable.json()["fork_origin"]["can_update"] is False

    for user in (OWNER, ADMIN):
        shown = await client.get(_path(fork_id), headers=as_user(user))
        refused = await _update(client, fork_id, user)
        for response in (shown, refused):
            assert response.status_code == 403, (user, response.text)
            assert "owner" in response.json()["detail"], response.text
    assert await _line_versions(session, fork_id) == 1


async def test_a_reader_who_cannot_open_the_fork_is_told_it_does_not_exist(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The fork is private, so another account learns nothing about it."""
    fork_id, _, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    shown = await client.get(_path(fork_id), headers=as_user(OWNER))
    refused = await _update(client, fork_id, OWNER)
    for response in (shown, refused):
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == f"no task {fork_id}"
    assert await _line_versions(session, fork_id) == 1


async def test_update_reads_both_origin_versions_through_the_read_rule(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A newer version the forker cannot open is never merged in, and a fork whose own
    origin version is out of the forker's reach has no update, as the chip shows."""
    fork_id, _, origin, newer = await _behind(session, client, bundle_storage, tmp_path)
    for task in (newer, origin):
        hidden = await client.patch(
            f"/tasks/{task.task_id}/visibility",
            json={"visibility": "private"},
            headers=as_user(OWNER),
        )
        assert hidden.status_code == 200, hidden.text
        shown = await client.get(_path(fork_id), headers=as_user(FORKER))
        refused = await _update(client, fork_id)
        for response in (shown, refused):
            assert response.status_code == 409, response.text
        assert await _line_versions(session, fork_id) == 1


async def test_a_newer_version_the_owner_may_only_read_is_never_copied(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Copying needs the access forking needs, so a version opened only through a
    benchmark View grant is named on the chip but neither offered nor applied."""
    fork_id, _, _, newer = await _behind(session, client, bundle_storage, tmp_path)
    hidden = await client.patch(
        f"/tasks/{newer.task_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(OWNER),
    )
    assert hidden.status_code == 200, hidden.text
    created = await client.post(
        "/custom-benchmarks", json=NEW_BENCHMARK, headers=as_user(OWNER)
    )
    assert created.status_code == 201, created.text
    benchmark_id = UUID(created.json()["benchmark_id"])
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            ordinal=0,
            task_id=newer.task_id,
            task_digest=newer.digest,
        )
    )
    await session.execute(
        sa.update(User).where(User.user_id == FORKER).values(email="forker@example.com")
    )
    await session.flush()
    view = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "forker@example.com", "can_edit": False},
    )
    assert view.status_code == 204, view.text

    read = await client.get(f"/tasks/{fork_id}", headers=as_user(FORKER))
    assert read.json()["fork_origin"] == {
        "version": 1,
        "latest_version": 2,
        "can_update": False,
    }
    shown = await client.get(_path(fork_id), headers=as_user(FORKER))
    refused = await _update(client, fork_id)
    for response in (shown, refused):
        assert response.status_code == 409, response.text
        assert "not run it" in response.json()["detail"], response.text
    assert await _line_versions(session, fork_id) == 1


async def test_a_current_fork_and_a_task_that_is_no_fork_have_no_update(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Update needs an origin with a newer accepted version, and only a fork has one."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    current = await _update(client, fork_id)
    assert current.status_code == 409, current.text
    assert "current" in current.json()["detail"], current.text

    not_a_fork = await _update(client, str(origin.task_id), OWNER)
    assert not_a_fork.status_code == 409, not_a_fork.text
    assert "fork" in not_a_fork.json()["detail"], not_a_fork.text
    assert await _line_versions(session, fork_id) == 1


async def test_an_update_applies_the_origins_changes_and_keeps_the_forks_own(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An origin change the fork never made lands, environment/ included; a fork-only
    edit stays and makes the version a draft; the member moves and the chip clears."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, benchmark_id = await _fork_into_benchmark(client, origin)
    edited = await _save(
        client, await _edit(client, fork_id, "instruction.md", "The fork's own.\n")
    )
    newer = await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {DOCKERFILE: FIXED_DOCKERFILE, "tests/test.sh": "#!/bin/bash\nexit 0\n"},
    )
    before = await client.get(f"/tasks/{edited}", headers=as_user(FORKER))
    assert before.json()["fork_origin"] == {
        "version": 1,
        "latest_version": 2,
        "can_update": True,
    }

    plan = await client.get(_path(edited), headers=as_user(FORKER))
    assert plan.status_code == 200, plan.text
    assert plan.json() == {
        "from_version": 1,
        "to_version": 2,
        "files": [
            {"path": DOCKERFILE, "source": "origin"},
            {"path": "instruction.md", "source": "fork"},
            {"path": "tests/test.sh", "source": "origin"},
        ],
    }
    applied = await _update(client, edited)
    assert applied.status_code == 201, applied.text
    body = applied.json()
    assert body["version"] == 3
    assert body["state"] == "draft"
    assert body["fork_origin"] == {
        "version": 2,
        "latest_version": None,
        "can_update": False,
    }

    files = await _files(session, bundle_storage, body["task_id"])
    origin_files = await _files(session, bundle_storage, newer.task_id)
    fork_files = await _files(session, bundle_storage, edited)
    for path in (DOCKERFILE, "tests/test.sh"):
        assert files[path] == origin_files[path], path
    for path in ("instruction.md", "task.toml"):
        assert files[path] == fork_files[path], path
    new = await session.get(Task, UUID(body["task_id"]))
    old = await session.get(Task, UUID(edited))
    assert new is not None and old is not None
    await session.refresh(old)
    assert new.forked_from_digest == newer.digest
    assert old.superseded_by_task_id == new.task_id
    members = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id).where(
                CustomBenchmarkTask.benchmark_id == UUID(benchmark_id)
            )
        )
    )
    assert members == [new.task_id]


async def test_an_update_holding_only_origin_content_takes_the_origins_review_state(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """With no file the owner edited, the new version is the origin's content under the
    fork's name, so it is accepted as origin v2 is."""
    fork_id, _, _, newer = await _behind(session, client, bundle_storage, tmp_path)
    applied = await _update(client, fork_id)
    assert applied.status_code == 201, applied.text
    assert applied.json()["state"] == "accepted"
    files = await _files(session, bundle_storage, applied.json()["task_id"])
    origin_files = await _files(session, bundle_storage, newer.task_id)
    fork_files = await _files(session, bundle_storage, fork_id)
    assert {path: digest for path, digest in files.items() if path != "task.toml"} == {
        path: digest for path, digest in origin_files.items() if path != "task.toml"
    }
    assert files["task.toml"] == fork_files["task.toml"]


async def test_a_file_both_changed_takes_the_origins_copy_unless_the_owner_keeps_theirs(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The origin's copy wins by default and leaves only origin content, so the version
    is accepted; keeping the fork's copy makes a draft. Only a conflict can be kept."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    first, _ = await _fork_into_benchmark(client, origin)
    second, _ = await _fork_into_benchmark(client, origin, "Second set")
    first = await _save(client, await _edit(client, first, "instruction.md", "A's.\n"))
    second = await _save(
        client, await _edit(client, second, "instruction.md", "B's.\n")
    )
    newer = await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {
            "instruction.md": "The origin's fix.\n",
            "tests/test.sh": "#!/bin/bash\nexit 0\n",
        },
    )
    plan = await client.get(_path(first), headers=as_user(FORKER))
    assert plan.json()["files"] == [
        {"path": "instruction.md", "source": "conflict"},
        {"path": "tests/test.sh", "source": "origin"},
    ]
    origin_files = await _files(session, bundle_storage, newer.task_id)

    taken = await _update(client, first)
    assert taken.status_code == 201, taken.text
    assert taken.json()["state"] == "accepted"
    taken_files = await _files(session, bundle_storage, taken.json()["task_id"])
    assert taken_files["instruction.md"] == origin_files["instruction.md"]

    not_a_conflict = await _update(client, second, keep_fork=["tests/test.sh"])
    assert not_a_conflict.status_code == 422, not_a_conflict.text
    assert await _line_versions(session, second) == 2
    kept = await _update(client, second, keep_fork=["instruction.md"])
    assert kept.status_code == 201, kept.text
    assert kept.json()["state"] == "draft"
    kept_files = await _files(session, bundle_storage, kept.json()["task_id"])
    fork_files = await _files(session, bundle_storage, second)
    assert kept_files["instruction.md"] == fork_files["instruction.md"]
    assert kept_files["tests/test.sh"] == origin_files["tests/test.sh"]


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


async def test_a_merge_equal_to_an_older_version_of_the_line_is_still_refused(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """When the origin's copy wins and the result is an earlier fork version, not the
    head, no version can hold it, so the update is refused and the fork stays behind."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    first_id = await _save(
        client, await _edit(client, fork_id, "instruction.md", "A\n")
    )
    head_id = await _save(
        client, await _edit(client, first_id, "instruction.md", "B\n")
    )
    await _origin(session, bundle_storage, tmp_path / "v2", {"instruction.md": "A\n"})

    refused = await _update(client, head_id)

    assert refused.status_code == 409, refused.text
    assert "already has exactly this content" in refused.json()["detail"]
    assert await _line_versions(session, head_id) == 3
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


@pytest.mark.parametrize("keep", [False, True])
async def test_a_folder_the_origin_made_a_file_is_one_conflict_over_its_subtree(
    session, client, users, bundle_storage, tmp_path: Path, keep: bool
) -> None:
    """The fork adds a file in a folder the origin turned into a file: one conflict,
    whose kept side wins the whole folder."""
    origin = await _origin(
        session, bundle_storage, tmp_path / "v1", {"tests/data/a.txt": "a\n"}
    )
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork_id = await _save(
        client, await _edit(client, fork_id, "tests/data/notes.txt", "mine\n")
    )
    newer = await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"tests/data": "a file now\n", "solution/notes.md": "newer\n"},
    )
    plan = await client.get(_path(fork_id), headers=as_user(FORKER))
    assert plan.status_code == 200, plan.text
    assert [
        file for file in plan.json()["files"] if file["path"].startswith("tests/")
    ] == [{"path": "tests/data", "source": "conflict"}]

    applied = await _update(client, fork_id, keep_fork=["tests/data"] if keep else [])
    assert applied.status_code == 201, applied.text
    files = await _files(session, bundle_storage, applied.json()["task_id"])
    held = sorted(path for path in files if path.startswith("tests/data"))
    if keep:
        assert held == ["tests/data/a.txt", "tests/data/notes.txt"]
    else:
        origin_files = await _files(session, bundle_storage, newer.task_id)
        assert held == ["tests/data"]
        assert files["tests/data"] == origin_files["tests/data"]


@pytest.mark.parametrize("keep", [False, True])
async def test_a_file_the_fork_added_where_the_origin_added_a_folder_is_one_conflict(
    session, client, users, bundle_storage, tmp_path: Path, keep: bool
) -> None:
    """The fork adds a file where the origin adds a folder of files: one conflict; the
    side the owner picks wins, with none of the other side's files under it."""
    origin = await _origin(session, bundle_storage, tmp_path / "v1")
    fork_id, _ = await _fork_into_benchmark(client, origin)
    fork_id = await _save(
        client, await _edit(client, fork_id, "tests/assets", "mine\n")
    )
    await _origin(
        session,
        bundle_storage,
        tmp_path / "v2",
        {"tests/assets/data.json": "{}\n", "solution/notes.md": "newer\n"},
    )
    plan = await client.get(_path(fork_id), headers=as_user(FORKER))
    assert plan.status_code == 200, plan.text
    assert [
        file for file in plan.json()["files"] if file["path"].startswith("tests/")
    ] == [{"path": "tests/assets", "source": "conflict"}]

    applied = await _update(client, fork_id, keep_fork=["tests/assets"] if keep else [])
    assert applied.status_code == 201, applied.text
    files = await _files(session, bundle_storage, applied.json()["task_id"])
    held = sorted(path for path in files if path.startswith("tests/assets"))
    assert held == (["tests/assets"] if keep else ["tests/assets/data.json"])


async def test_a_kept_path_that_is_no_conflict_is_refused_by_that_path_alone(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The refusal names the first kept path the update offers no choice for."""
    fork_id, _, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    refused = await _update(client, fork_id, keep_fork=["zzz.md", "aaa.md"])
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail.endswith("zzz.md"), detail
    assert "aaa.md" not in detail, detail
    assert await _line_versions(session, fork_id) == 1


async def test_a_draft_that_changed_only_a_files_mode_holds_the_update(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A mode change is an unsaved edit: the update refuses and the draft keeps it."""
    fork_id, _, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    opened = await client.post(f"/tasks/{fork_id}/drafts", headers=as_user(FORKER))
    assert opened.status_code == 200, opened.text
    draft = opened.json()
    compiled = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=as_user(FORKER),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": task_authoring_schema()["schema_digest"],
            "file_mutations": [
                {
                    "op": "write_text",
                    "path": "instruction.md",
                    "content": (SHARED_TASK_BUNDLE_DIR / "instruction.md").read_text(),
                    "mode": "0755",
                }
            ],
        },
    )
    assert compiled.status_code == 200, compiled.text
    current = compiled.json()["draft"]["current"]
    fork = await session.get(Task, UUID(fork_id))
    assert fork is not None and current["harbor_digest"] == fork.digest

    preview = await client.get(_path(fork_id), headers=as_user(FORKER))
    held = await _update(client, fork_id)
    for response in (preview, held):
        assert response.status_code == 409, response.text
        assert "save or discard your draft first" in response.json()["detail"]
    assert await _line_versions(session, fork_id) == 1
    modes = {
        entry.path: entry.mode
        for entry in await manifest_entries_at(
            bundle_storage, current["manifest_digest"]
        )
    }
    assert modes["instruction.md"] == 0o755


async def test_an_unsaved_draft_holds_the_update_until_it_is_saved(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """An update would leave unsaved edits on a version that can no longer save, so it
    is refused until they are saved; a saved draft does not block it."""
    fork_id, _, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    draft = await _edit(client, fork_id, "instruction.md", "Not saved yet.\n")
    preview = await client.get(_path(fork_id), headers=as_user(FORKER))
    assert preview.status_code == 409, preview.text
    assert "save or discard your draft first" in preview.json()["detail"]
    held = await _update(client, fork_id)
    assert held.status_code == 409, held.text
    assert "save or discard your draft first" in held.json()["detail"], held.text
    assert await _line_versions(session, fork_id) == 1

    saved = await _save(client, draft)
    applied = await _update(client, saved)
    assert applied.status_code == 201, applied.text


async def test_a_clean_draft_follows_the_update_so_its_next_edit_saves(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A draft holding no unsaved edit moves to the new version, as after a save, so the
    owner's next edit in it saves as the version after."""
    fork_id, _, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    opened = await client.post(f"/tasks/{fork_id}/drafts", headers=as_user(FORKER))
    assert opened.status_code == 200, opened.text
    applied = await _update(client, fork_id)
    assert applied.status_code == 201, applied.text

    draft = await _edit(client, applied.json()["task_id"], "instruction.md", "Next.\n")

    assert draft["draft_id"] == opened.json()["draft_id"]
    saved = await session.get(Task, UUID(await _save(client, draft)))
    assert saved is not None and saved.version == 3


async def test_an_update_takes_the_newer_origin_versions_labels(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The update holds the newer origin version's files, so it takes that version's
    labels, as a fork takes its parent's, rather than the old version's."""
    fork_id, _, _, newer = await _behind(session, client, bundle_storage, tmp_path)
    fork = await session.get(Task, UUID(fork_id))
    await label_task(session, fork, secondary_confidence=0.5)
    await label_task(session, newer, secondary_confidence=0.9)

    applied = await _update(client, fork_id)

    assert applied.status_code == 201, applied.text
    labels = await task_labels(session, UUID(applied.json()["task_id"]))
    assert labels == await task_labels(session, newer.task_id)


async def test_an_update_of_a_generated_fork_awaits_its_own_approval(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The insert trigger gives the new version an unapproved Skill2Env origin row, as
    it gives a first fork, so an update holding only origin content stays a draft."""
    origin = await _accepted_parent(
        session, bundle_storage, tmp_path, "gen", generated=True
    )
    # A generated task is private until shared, and its owner saves its next version.
    origin.visibility = TaskVisibility.PRIVATE
    await session.flush()
    fork_id, _ = await _fork_into_benchmark(client, origin)
    newer_id = await _save(
        client, await _edit(client, str(origin.task_id), "instruction.md", "Two.\n")
    )
    await session.execute(
        sa.update(Skill2EnvTaskOrigin)
        .where(Skill2EnvTaskOrigin.task_id == UUID(newer_id))
        .values(security_approved_at=sa.func.now())
    )
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == UUID(newer_id))
        .values(state=ReviewState.ACCEPTED)
    )

    applied = await _update(client, fork_id)

    assert applied.status_code == 201, applied.text
    assert applied.json()["state"] == "draft"
    row = await session.get(Skill2EnvTaskOrigin, UUID(applied.json()["task_id"]))
    assert row is not None and row.security_approved_at is None


async def test_an_update_names_the_origin_version_it_was_shown(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """A newer origin version accepted after the plan was read changes what the owner
    chose from, so the old choice is refused rather than applied to it."""
    fork_id, _, _, _ = await _behind(session, client, bundle_storage, tmp_path)
    await _origin(
        session, bundle_storage, tmp_path / "v3", {"instruction.md": "Three.\n"}
    )
    stale = await _update(client, fork_id)
    assert stale.status_code == 409, stale.text
    assert await _line_versions(session, fork_id) == 1


async def test_runs_on_the_old_version_stay_where_they_are(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """The update moves the member; every run row on the old version is left as it was,
    and the new version holds none."""
    fork_id, benchmark_id, _, _ = await _behind(
        session, client, bundle_storage, tmp_path
    )
    launched = await client.post(
        "/run-groups",
        headers=as_user(FORKER),
        json={
            "custom_benchmark_id": benchmark_id,
            "selection": {"mode": "all"},
            "idempotency_key": "before-update",
            "run": {
                "agents": ["nop"],
                "n_attempts": 1,
                "sandbox": {"provider": "docker"},
            },
        },
    )
    assert launched.status_code == 202, launched.text
    job = await session.get(
        JobSubmission, UUID(launched.json()["children"][0]["job_id"])
    )
    fork = await session.get(Task, UUID(fork_id))
    assert job is not None and fork is not None
    _fail(job, stage="grader", reason="runner_transport")
    await _keep_trial(session, job, fork, tmp_path / "trial", bundle_storage)
    await session.flush()

    async def counts(task_id: UUID) -> list[int]:
        """Run rows on *task_id*: group tasks, attempt slots and trials."""
        return [
            await session.scalar(
                sa.select(sa.func.count()).select_from(table).where(column == task_id)
            )
            for table, column in (
                (RunGroupTask, RunGroupTask.task_id),
                (RunGroupAttemptSlot, RunGroupAttemptSlot.task_id),
                (Trial, Trial.task_id),
            )
        ]

    before = await counts(fork.task_id)
    assert all(before), before
    applied = await _update(client, fork_id)
    assert applied.status_code == 201, applied.text
    assert await counts(fork.task_id) == before
    assert await counts(UUID(applied.json()["task_id"])) == [0, 0, 0]


def test_merge_paths_makes_each_outermost_file_folder_clash_one_conflict() -> None:
    """Each clash root is one conflict its subtree follows; "a-b" beside root "a" and
    the paths only one side changed keep their own sources."""

    def tree(files: dict[str, str]) -> dict[str, LayerEntry]:
        """Layer entries for *files*, path to digest."""
        return {path: LayerEntry(path=path, digest=d) for path, d in files.items()}

    base = tree({"a/x": "1", "b": "1", "c/y": "1", "a-b": "1", "d": "1"})
    fork = tree({"a": "2", "b/z": "2", "c/y": "2", "a-b": "2", "d": "1"})
    origin = tree({"a/x": "3", "a/w": "3", "b": "3", "c/y": "1", "a-b": "1", "d": "3"})
    merged = merge_paths(base, fork, origin)
    assert {path: (merge.source, merge.under) for path, merge in merged.items()} == {
        "a": ("conflict", None),
        "a/w": ("origin", "a"),
        "a/x": ("conflict", "a"),
        "a-b": ("fork", None),
        "b": ("conflict", None),
        "b/z": ("fork", "b"),
        "c/y": ("fork", None),
        "d": ("origin", None),
    }


@pytest.mark.parametrize("operation", ["merge", "complete_folders"])
def test_fork_update_keeps_python_work_within_the_manifest_path_budget(
    operation: str,
) -> None:
    """Explicit directory chains must not repeatedly rebuild every ancestor object."""
    import sys

    directories = {
        path: LayerEntry(path=path, directory=True)
        for depth in range(1, 81)
        for path in ["/".join(["a"] * depth)]
    }
    leaf = "/".join(["a"] * 80) + "/x"
    base = {
        **directories,
        leaf: LayerEntry(path=leaf, digest="sha256:" + "1" * 64, size=1, mode=0o644),
    }
    origin = {
        **directories,
        leaf: LayerEntry(path=leaf, digest="sha256:" + "2" * 64, size=1, mode=0o644),
    }
    budget = 8 * sum(map(len, base))
    calls = 0

    def count_calls(frame, event, arg) -> None:
        """Bound Python work independently of machine speed or wall-clock noise."""
        nonlocal calls
        if event == "call":
            calls += 1
            assert calls <= budget, (
                "fork update rebuilt ancestors beyond its path-byte budget"
            )

    previous = sys.getprofile()
    try:
        sys.setprofile(count_calls)
        if operation == "merge":
            merged = merge_paths(base, base, origin)
        else:
            chosen = dict(base)
            _complete_folders(chosen)
    finally:
        sys.setprofile(previous)
    if operation == "merge":
        assert merged[leaf].source == "origin"
        assert all(merge.under is None for merge in merged.values())
    else:
        assert chosen == base


@pytest.mark.parametrize("explicit_directories", [False, True])
def test_merge_paths_preserves_deep_clashes_and_compared_origin(
    explicit_directories: bool,
) -> None:
    """Deep explicit and implicit folders keep subtree picks, sibling paths and the
    renamed comparison separate from the origin entry eventually copied."""
    prefix = "/".join(["a"] * 1250)
    directories = (
        {
            path: LayerEntry(path=path, directory=True)
            for depth in range(1, 1251)
            for path in ["/".join(["a"] * depth)]
        }
        if explicit_directories
        else {}
    )

    def tree(files: dict[str, str]) -> dict[str, LayerEntry]:
        """Production-shaped file entries below the deep common prefix."""
        return {
            **directories,
            **{
                f"{prefix}/{path}": LayerEntry(
                    path=f"{prefix}/{path}",
                    digest="sha256:" + digest * 64,
                    size=1,
                    mode=0o644,
                )
                for path, digest in files.items()
            },
        }

    base = tree({"a/x": "1", "b": "1", "c/y": "1", "a-b": "1", "d": "1"})
    fork = tree({"a": "2", "b/z": "2", "c/y": "2", "a-b": "2", "d": "1"})
    origin = tree(
        {"a/x": "3", "a/w": "3", "b": "3", "c/y": "1", "a-b": "1", "d/x": "3"}
    )
    compared = dict(origin)
    for entries in (base, fork, compared):
        entries["task.toml"] = LayerEntry(
            path="task.toml", digest="sha256:" + "4" * 64, size=1, mode=0o644
        )
    origin["task.toml"] = LayerEntry(
        path="task.toml", digest="sha256:" + "5" * 64, size=1, mode=0o644
    )
    if explicit_directories:
        for entries in (origin, compared):
            entries[f"{prefix}/empty"] = LayerEntry(
                path=f"{prefix}/empty", directory=True
            )
        fork[f"{prefix}/empty"] = LayerEntry(
            path=f"{prefix}/empty", digest="sha256:" + "6" * 64, size=1, mode=0o644
        )

    merged = merge_paths(base, fork, origin, compared_origin=compared)
    expected = {
        "a": ("conflict", None),
        "a/w": ("origin", f"{prefix}/a"),
        "a/x": ("conflict", f"{prefix}/a"),
        "a-b": ("fork", None),
        "b": ("conflict", None),
        "b/z": ("fork", f"{prefix}/b"),
        "c/y": ("fork", None),
        "d": ("origin", None),
        "d/x": ("origin", None),
    }
    if explicit_directories:
        expected["empty"] = ("conflict", None)
    assert {
        path.removeprefix(prefix + "/"): (merge.source, merge.under)
        for path, merge in merged.items()
        if merge.is_file
    } == {**expected, "task.toml": (None, None)}
    assert merged["task.toml"].origin == origin["task.toml"]
    assert all(merged[path].source is None for path in directories)


def test_parent_completion_keeps_entries_and_fills_each_missing_directory() -> None:
    """A known parent stops one walk but gets its own turn; empty folders and file
    modes survive while missing ancestors are materialized without recursion."""
    prefix = "/".join(["a"] * 1250)
    leaf = f"{prefix}/x"
    chosen = {
        leaf: LayerEntry(path=leaf, digest="sha256:" + "1" * 64, size=1, mode=0o755),
        "a/a": LayerEntry(path="a/a", directory=True),
        "empty": LayerEntry(path="empty", directory=True),
        "a-b/x": LayerEntry(
            path="a-b/x", digest="sha256:" + "2" * 64, size=1, mode=0o644
        ),
    }
    before = dict(chosen)
    _complete_folders(chosen)
    assert all(chosen[path] == entry for path, entry in before.items())
    assert chosen == {
        **before,
        **{
            path: LayerEntry(path=path, directory=True)
            for depth in range(1, 1251)
            for path in ["/".join(["a"] * depth)]
        },
        "a-b": LayerEntry(path="a-b", directory=True),
    }
