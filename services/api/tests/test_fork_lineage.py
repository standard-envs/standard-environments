"""`unedited_forks` judges a fork's line by its lineage and, once a version is deleted,
by its files."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_benchmark_builder_tools import (
    OWNER,
    REWORDED,
    _added,
    _built,
    _chat,
    _parents,
    _replied,
    _republished,
)

from ge_api.db.tables import CustomBenchmarkTask, Task
from ge_api.services import fork_lineage
from ge_api.services.authoring import create_or_resume_fork_draft, write_draft_file
from ge_api.services.benchmark_builder_tools import BuilderTools, lock_built_benchmark
from ge_api.services.bundles import ingest_bundle
from ge_api.services.fork_lineage import unedited_forks
from ge_api.services.fork_updates import apply_update
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.private_versions import save_private_version
from ge_api.services.task_deletion import remove_version
from ge_api.testing import write_bundle
from ge_core.models.task import TaskVisibility


async def _removed(session, task: Task) -> None:
    """`remove_version` as its own request, after the update's, which this session
    stands in for."""
    forget_for_harness(session)
    await remove_version(session, task)


async def test_unedited_handles_more_task_ids_than_asyncpg_parameters(
    session, users, bundle_storage, tmp_path
) -> None:
    """A benchmark's member lookup stays one array bind at any list size."""
    parents = await _parents(session, bundle_storage, tmp_path, 1)
    chat = await _chat(session)
    _, members = await _built(session, bundle_storage, chat, parents)
    task_ids = [uuid4() for _ in range(32767)]
    task_ids.append(members[0])

    unedited = await _unedited_ids(session, bundle_storage, task_ids)

    assert len(task_ids) > 32767
    assert len(set(task_ids)) == len(task_ids)
    assert unedited == {members[0]}


async def _unedited_ids(session, storage, task_ids) -> set[UUID]:
    """The tasks among *task_ids* the builder reuses as their origin's files."""
    return await unedited_forks(session, OWNER, storage, task_ids)


async def _pushed_edit(session, storage, tmp_path, fork: Task) -> Task:
    """OWNER pushes a reworded instruction as the fork line's next version."""
    root = write_bundle(tmp_path / "push", name=fork.qualified_name)
    (root / "instruction.md").write_text("Pushed from the command line.\n")
    return (await ingest_bundle(session, storage, OWNER, root, layered=True)).task


@pytest.mark.parametrize(
    ("edit", "reused"), [("none", True), ("draft", False), ("push", False)]
)
async def test_a_member_whose_line_lost_a_version_is_judged_by_its_files(
    session, users, bundle_storage, tmp_path, edit, reused
) -> None:
    """With a version deleted the lineage cannot show an edit, so the member counts as
    unedited only while its files are its origin's."""
    parents = await _parents(session, bundle_storage, tmp_path, 1)
    chat = await _chat(session)
    if edit == "draft":
        await _built(session, bundle_storage, chat, parents)
        draft = (
            await create_or_resume_fork_draft(
                session, bundle_storage, OWNER, parents[0].task_id, name="p-task-0-mine"
            )
        ).draft
        draft = await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "instruction.md",
            "Edited on the page.\n",
            expected_revision=draft.current_revision_id,
        )
        first = await save_private_version(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
        )
        await _added(session, chat, first)
        head = first
    else:
        _, members = await _built(session, bundle_storage, chat, parents)
        first = await session.get(Task, members[0])
        assert first is not None
        head = first
        if edit == "push":
            head = await _pushed_edit(session, bundle_storage, tmp_path, first)
    await _republished(session, bundle_storage, tmp_path, parents[0])
    updated = await apply_update(
        session,
        bundle_storage,
        OWNER,
        head.task_id,
        to_version=2,
        keep_fork=["instruction.md"] if edit != "none" else [],
    )
    await _removed(session, head)

    assert updated.version == head.version + 1
    expected = {updated.task_id} if reused else set()
    assert await _unedited_ids(session, bundle_storage, [updated.task_id]) == expected


@pytest.mark.parametrize(
    "cause", ["origin hidden", "files missing", "manifest damaged"]
)
async def test_a_member_whose_files_cannot_be_read_counts_as_edited(
    session, users, bundle_storage, tmp_path, cause
) -> None:
    """A hidden origin, a missing bundle or a damaged manifest cannot prove a member
    unedited, so a deleted version leaves it counted as edited."""
    parents = await _parents(session, bundle_storage, tmp_path, 1)
    chat = await _chat(session)
    _, members = await _built(session, bundle_storage, chat, parents)
    first = await session.get(Task, members[0])
    assert first is not None
    newer = await _republished(session, bundle_storage, tmp_path, parents[0])
    updated = await apply_update(
        session, bundle_storage, OWNER, first.task_id, to_version=2
    )
    await _removed(session, first)
    assert await _unedited_ids(session, bundle_storage, [updated.task_id]) == {
        updated.task_id
    }

    if cause == "origin hidden":
        newer.visibility = TaskVisibility.PRIVATE
        await session.flush()
    elif cause == "files missing":
        assert updated.archive_digest is not None
        assert await bundle_storage.delete(updated.archive_digest)
    else:
        assert updated.archive_digest is not None
        damaged = bundle_storage._path_for(updated.archive_digest)
        damaged.chmod(0o644)
        damaged.write_bytes(b'{"damaged": true}')

    assert await _unedited_ids(session, bundle_storage, [updated.task_id]) == set()


async def test_a_member_caught_up_past_its_lineage_is_judged_by_its_lineage(
    session, users, bundle_storage, tmp_path
) -> None:
    """A pushed edit equal to the origin's next version is caught up to it with no new
    version, yet its lineage names the older one, whose files it does not hold."""
    parents = await _parents(session, bundle_storage, tmp_path, 1)
    chat = await _chat(session)
    _, members = await _built(session, bundle_storage, chat, parents)
    first = await session.get(Task, members[0])
    assert first is not None
    root = write_bundle(tmp_path / "push", name=first.qualified_name)
    (root / "instruction.md").write_text(REWORDED)
    pushed = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    await _republished(session, bundle_storage, tmp_path, parents[0], image=False)
    caught = await apply_update(
        session, bundle_storage, OWNER, pushed.task_id, to_version=2
    )
    assert caught.task_id == pushed.task_id
    await _removed(session, first)

    assert await _unedited_ids(session, bundle_storage, [pushed.task_id]) == set()


class CountingStorage:
    """A store that counts each call made through it and serves it from *inner*."""

    def __init__(self, inner) -> None:
        """Wrap *inner* with a count of zero."""
        self.inner = inner
        self.reads = 0

    def __getattr__(self, name: str):
        """The wrapped store's method, counted when called."""
        method = getattr(self.inner, name)

        def counted(*args, **kwargs):
            """Count the call, then make it."""
            self.reads += 1
            return method(*args, **kwargs)

        return counted


async def test_only_a_line_missing_a_version_has_its_files_read(
    session, users, bundle_storage, tmp_path
) -> None:
    """A line with every version is judged from SQL alone; one with a deleted version
    reads only that member's own files."""
    parents = await _parents(session, bundle_storage, tmp_path, 2)
    chat = await _chat(session)
    _, members = await _built(session, bundle_storage, chat, parents)
    await _republished(session, bundle_storage, tmp_path, parents[1])
    first = await session.get(Task, members[1])
    assert first is not None
    updated = await apply_update(
        session, bundle_storage, OWNER, first.task_id, to_version=2
    )
    counting = CountingStorage(bundle_storage)

    whole = await unedited_forks(
        session, OWNER, counting, [members[0], updated.task_id]
    )

    assert whole == {members[0], updated.task_id}
    assert counting.reads == 0
    await _removed(session, first)

    alone = await unedited_forks(session, OWNER, counting, [updated.task_id])
    alone_reads, counting.reads = counting.reads, 0
    gapped = await unedited_forks(
        session, OWNER, counting, [members[0], updated.task_id]
    )

    assert alone == {updated.task_id}
    assert gapped == whole
    assert alone_reads > 0
    assert counting.reads == alone_reads


@pytest.mark.parametrize("edited", [False, True])
async def test_a_build_reads_a_lost_version_members_files_once(
    session, users, bundle_storage, tmp_path, monkeypatch, edited
) -> None:
    """The lock and the build both judge the members, as the route runs them in one
    request; a member whose line lost a version has its files read once, either way."""
    parents = await _parents(session, bundle_storage, tmp_path, 2)
    chat = await _chat(session)
    _, members = await _built(session, bundle_storage, chat, parents)
    first = await session.get(Task, members[1])
    assert first is not None
    head = first
    if edited:
        head = await _pushed_edit(session, bundle_storage, tmp_path, first)
        # Review finding shown invalid: `_built` lists a 2-pick build's members by
        # ordinal, so `first` holds the last one (1); after its delete `_added` counts
        # 1 member and writes ordinal 1, which is free again.
        await session.execute(
            sa.delete(CustomBenchmarkTask).where(
                CustomBenchmarkTask.task_id == first.task_id
            )
        )
        await _added(session, chat, head)
    newer = await _republished(session, bundle_storage, tmp_path, parents[1])
    updated = await apply_update(
        session,
        bundle_storage,
        OWNER,
        head.task_id,
        to_version=2,
        keep_fork=["instruction.md"] if edited else [],
    )
    await _removed(session, head)
    live = await session.scalars(
        sa.select(CustomBenchmarkTask.task_id).where(
            CustomBenchmarkTask.benchmark_id == chat.built_benchmark_id
        )
    )
    assert set(live) == {members[0], updated.task_id}
    verdict = set() if edited else {updated.task_id}
    assert await _unedited_ids(session, bundle_storage, [updated.task_id]) == verdict
    picks = [parents[0], newer]
    tools, later = await _replied(session, bundle_storage, chat, picks)
    conflict = await tools.call("build_benchmark", {"list_id": later})
    tools, list_id = await _replied(
        session, bundle_storage, chat, picks, settles=conflict["member_digest"]
    )
    # Review finding shown invalid (PR 2801): this PR claims one file read per build
    # call, not a faster build, so the witness counts reads.
    reads: list[UUID] = []
    judged = fork_lineage.holds_origin_files

    async def counted(session, principal, storage, fork):
        """Count each read of a member's files, then make it."""
        reads.append(fork.task_id)
        return await judged(session, principal, storage, fork)

    monkeypatch.setattr(fork_lineage, "holds_origin_files", counted)
    lock = await lock_built_benchmark(
        session, OWNER, bundle_storage, chat, "build_benchmark", {"list_id": list_id}
    )
    builder = BuilderTools(session, bundle_storage, OWNER, chat, tools.turn, lock)
    built = await builder.call("build_benchmark", {"list_id": list_id})

    if reads.count(updated.task_id) > 1:
        pytest.fail(
            f"RED-WITNESS builder-file-reads reads={reads.count(updated.task_id)}"
        )
    assert reads == [updated.task_id]
    assert built["status"] == "built", built
