"""Canonical membership edits reach both dataset audiences on their next read."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import ADMIN, OWNER
from dataset_reads_api_support import _member, _publication
from leaderboard_model_consistency_support import _save

from ge_api.db.tables import CanonicalDatasetTask, Dataset
from ge_api.services import analyze_rebuild
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.analyze_parts import DEFINITION, marks_of
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.analyze_stats import mark_dataset_boards
from ge_api.testing import drain_score_queue, setup_page, stored_setup, worker_sessions
from ge_core.ports.identity import Principal, Role


async def _dataset(session, count):
    """Create a distinct publication with production-shaped pinned task members."""
    seed = str(uuid4())
    dataset = await _publication(
        session, name=f"membership-{seed}", seed=seed, task_count=count
    )
    tasks = [
        await _member(session, dataset, ordinal=index, seed=seed)
        for index in range(count)
    ]
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset)
        .values(app_identities=[])
    )
    return dataset, tasks


async def _audiences(session, dataset, tasks):
    """Prepare public and personal settings that select the same surviving task."""
    contexts = []
    for kind, user, role in (
        ("public", ADMIN, Role.ADMIN),
        ("custom", OWNER, Role.CONTRIBUTOR),
    ):
        owner = groups.ModelGroupOwner(
            dataset, Principal(user_id=user, role=role), kind=kind
        )
        contexts.append(await _save(session, owner, tasks[:1]))
    return contexts


async def _member_values(session, dataset, ordinal):
    """Copy an actual pinned membership row before removing or replacing its edge."""
    row = await session.get(CanonicalDatasetTask, (dataset, ordinal))
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


async def _change_membership(session, change, member, replacement):
    """Edit pinned membership and its declared count without changing model settings."""
    table = CanonicalDatasetTask
    edge = (table.dataset_id == member["dataset_id"]) & (
        table.ordinal == member["ordinal"]
    )
    if change == "insert":
        await session.execute(sa.insert(table).values(member))
    elif change == "delete":
        await session.execute(sa.delete(table).where(edge))
    else:
        values = {
            key: value
            for key, value in replacement.items()
            if key not in {"dataset_id", "ordinal"}
        }
        await session.execute(sa.update(table).where(edge).values(values))
    await session.execute(
        sa.update(Dataset)
        .where(Dataset.dataset_id == member["dataset_id"])
        .values(task_count=1 if change == "delete" else 2)
    )


@pytest.mark.parametrize("change", ["insert", "delete", "update"])
async def test_canonical_membership_reaches_each_audience_and_heals_the_public_page(
    session, users, change
):
    """Reads see the edit at once, and the publish that writes it marks each setup by
    definition, so its page is rebuilt."""
    dataset, tasks = await _dataset(session, 3)
    member = await _member_values(session, dataset, 1)
    replacement = await _member_values(session, dataset, 2)
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(
            CanonicalDatasetTask.dataset_id == dataset,
            CanonicalDatasetTask.ordinal.in_([1, 2] if change == "insert" else [2]),
        )
    )
    await session.execute(
        sa.update(Dataset)
        .where(Dataset.dataset_id == dataset)
        .values(task_count=1 if change == "insert" else 2)
    )
    public, personal = await _audiences(session, dataset, tasks)
    await drain_score_queue(session)
    await session.refresh(public.row)
    assert not public.row.dirty and await setup_page(session, public.row) is not None
    versions = {
        context.row.id: (await groups.read_model_settings(session, context)).version
        for context in (public, personal)
    }
    await _change_membership(session, change, member, replacement)
    expected = {tasks[0].task_id}
    if change != "delete":
        expected.add(tasks[2 if change == "update" else 1].task_id)
    for context in (public, personal):
        latest = await groups.model_group_context(session, context.owner)
        metadata = await groups.read_model_settings(session, latest)
        assert metadata.version == versions[context.row.id]
        assert {task.task_id for task in metadata.tasks} == expected
        assert metadata.task_ids == [tasks[0].task_id]
        assert not metadata.unavailable
    session.sync_session.info.pop(REBUILD_KEY, None)
    # The publish is the one writer of membership, and it marks right after.
    await mark_dataset_boards(session, dataset)
    await session.flush()
    boards = []
    for context in (public, personal):
        await session.refresh(context.row)
        assert context.row.dirty
        boards.append((await stored_setup(session, context.row)).board_id)
    marks = await marks_of(session, boards)
    assert sorted(marks) == sorted(boards)
    assert {why for _, why in marks.values()} == {DEFINITION}
    assert session.sync_session.info[REBUILD_KEY] == {("dataset", dataset)}
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    for context in (public, personal):
        await session.refresh(context.row)
        assert not context.row.dirty
        assert await setup_page(session, context.row) is not None
    assert not await marks_of(session, boards)
