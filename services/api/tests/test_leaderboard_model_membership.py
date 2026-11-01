"""Canonical membership edits invalidate both dataset model audiences together."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from leaderboard_model_api_support import prepare_personal_model_pages
from test_custom_benchmark_rounds_api import ADMIN, OWNER
from test_dataset_reads_api import _member, _publication
from test_leaderboard_model_consistency import _save

from ge_api.db.tables import CanonicalDatasetTask, Dataset, LeaderboardModelSettings
from ge_api.services import analyze_rebuild
from ge_api.services import leaderboard_model_groups as groups
from ge_api.testing import drain_score_queue, worker_sessions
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
async def test_canonical_membership_invalidates_dataset_model_audiences(
    session, users, monkeypatch, change
):
    """Each membership event clears affected pages and commits one owner refresh."""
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
    affected = await _audiences(session, dataset, tasks)
    other, other_tasks = await _dataset(session, 1)
    controls = await _audiences(session, other, other_tasks)
    await drain_score_queue(session)
    await prepare_personal_model_pages(worker_sessions(session), dataset, [OWNER])
    await prepare_personal_model_pages(worker_sessions(session), other, [OWNER])
    previous = {}
    for context in affected + controls:
        await session.refresh(context.row)
        row = context.row
        assert not row.dirty and row.aggregate_page is not None
        assert row.aggregate_fingerprint is not None
        current = await groups.read_model_settings(session, context)
        previous[row.id] = (
            row.updated_at,
            row.aggregate_page,
            row.aggregate_fingerprint,
            current.version,
            frozenset(task.task_id for task in current.tasks),
        )
    requested = []

    def record(owners):
        """Observe the actual commit hook's coalesced owner workflow request."""
        requested.extend(owners)

    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", record)
    async with worker_sessions(session)() as writer, writer.begin():
        await _change_membership(writer, change, member, replacement)
        for context in affected:
            row = await writer.get(LeaderboardModelSettings, context.row.id)
            assert row is not None
            assert row.dirty and row.aggregate_page is None
            assert row.updated_at > previous[row.id][0]
        assert requested == []
    assert requested == [("dataset", dataset)]
    expected = {tasks[0].task_id}
    if change != "delete":
        expected.add(tasks[2 if change == "update" else 1].task_id)
    for context in affected:
        await session.refresh(context.row)
        assert context.row.dirty and context.row.aggregate_page is None
        latest = await groups.model_group_context(session, context.owner)
        metadata = await groups.read_model_settings(session, latest)
        assert metadata.version == previous[context.row.id][3]
        assert {task.task_id for task in metadata.tasks} == expected
        assert expected != previous[context.row.id][4]
        assert metadata.task_ids == [tasks[0].task_id]
        assert not metadata.unavailable
    for context in controls:
        await session.refresh(context.row)
        current = await groups.read_model_settings(session, context)
        assert not context.row.dirty
        assert (
            context.row.updated_at,
            context.row.aggregate_page,
            context.row.aggregate_fingerprint,
            current.version,
            frozenset(task.task_id for task in current.tasks),
        ) == previous[context.row.id]
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    await session.refresh(affected[1].row)
    assert affected[1].row.dirty
    await prepare_personal_model_pages(worker_sessions(session), dataset, [OWNER])
    for context in affected:
        await session.refresh(context.row)
        assert not context.row.dirty and context.row.aggregate_page is not None
        latest = await groups.model_group_context(session, context.owner)
        assert context.row.aggregate_fingerprint == await groups._fingerprint(
            session, latest
        )
        assert context.row.aggregate_fingerprint != previous[context.row.id][2]
