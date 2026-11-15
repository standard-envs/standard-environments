"""Stored benchmark facets: the marks and notices each migration trigger arm leaves,
for the arms `test_benchmark_facets` leaves untested."""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_benchmark_facets import (
    _built,
    _capability_of,
    _committed_catalog,
    _marked,
    _marks_and_rebuilds,
    _membership,
    _orphan,
    _task_count,
)

import ge_api.services.site_counts as site_counts_service
from ge_api.db.tables import BenchmarkFacetStale as Stale
from ge_api.db.tables import (
    CanonicalDatasetTask,
    Task,
    TaskTaxonomyAssignment,
)
from ge_core.models.task import TaskVisibility

pytestmark = pytest.mark.usefixtures("users")


#: Sent last; notices arrive in commit order, so those before it are the writes' own.
END = "end"


async def test_a_committed_facet_write_notifies_the_api(isolated_engine) -> None:
    """An assignment edit and a task label edit each send one site counts notice at
    commit (neither table has a site counts trigger); a write marking nothing, none."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _dataset_id, tasks = await _committed_catalog(sessions)
    channel = site_counts_service.SITE_COUNTS_CHANNEL
    async with isolated_engine.connect() as listening:
        raw = (await listening.get_raw_connection()).driver_connection
        heard: asyncio.Queue[str] = asyncio.Queue()

        def hear(_connection, _pid, _channel: str, payload: str) -> None:
            """Keep each notification's payload."""
            heard.put_nowait(payload)

        await raw.add_listener(channel, hear)
        writes = (
            sa.text("DELETE FROM task_taxonomy_assignments WHERE false"),
            _capability_of(tasks[0]).values(term_key="coding_software_maintenance"),
            sa.update(Task)
            .where(Task.task_id == tasks[1].task_id)
            .values(domain="Health & Medicine"),
            sa.select(sa.func.pg_notify(channel, END)),
        )
        for write in writes:
            async with sessions() as writer:
                await writer.execute(write)
                await writer.commit()
        payloads = [await asyncio.wait_for(heard.get(), timeout=5)]
        while payloads[-1] != END:
            payloads.append(await asyncio.wait_for(heard.get(), timeout=5))
    assert payloads == ["", "", END]


async def test_a_legacy_category_edit_marks_its_publication(
    session: AsyncSession,
) -> None:
    """A built member with no capability assignment counts its legacy category, so
    changing only `category` marks and rebuilds its publication."""
    dataset_id, members, _orphan = await _built(session, "facet-category")
    members[1].category = "Coding & Software Maintenance"
    await session.flush()
    keys = await _marks_and_rebuilds(session, dataset_id)
    assert "coding_software_maintenance" in keys


async def test_a_member_made_benchmark_marks_its_publication(
    session: AsyncSession,
) -> None:
    """A member built while private enters the pairs once it is made benchmark."""
    dataset_id, members, _orphan = await _built(session, "facet-promote")
    members[0].visibility = TaskVisibility.PRIVATE
    await session.flush()
    await _marks_and_rebuilds(session, dataset_id)
    members[0].visibility = TaskVisibility.BENCHMARK
    await session.flush()
    assert "finance_accounting" in await _marks_and_rebuilds(session, dataset_id)


async def test_a_member_moved_between_publications_marks_both(
    session: AsyncSession,
) -> None:
    """One UPDATE moving a member marks the publication it left and the one it joined;
    no production writer moves a member today, so the arm is held for one that does."""
    source, members, _spare = await _built(session, "facet-leave")
    target, _members, _target_spare = await _built(session, "facet-join")
    await _task_count(session, source, 1)
    await _task_count(session, target, 3)
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.task_id == members[1].task_id)
        .values(dataset_id=target, ordinal=2)
    )
    await _marks_and_rebuilds(session, source, target)


async def test_an_assignment_moved_between_tasks_marks_both_publications(
    session: AsyncSession,
) -> None:
    """One UPDATE moving an assignment to another publication's task marks both; no
    production writer moves an assignment today, so the arm waits for one that does."""
    source, members, _spare = await _built(session, "facet-give")
    target, takers, _target_spare = await _built(session, "facet-take")
    run_id = await session.scalar(
        sa.select(TaskTaxonomyAssignment.classification_id).where(
            TaskTaxonomyAssignment.task_id == takers[1].task_id
        )
    )
    await session.execute(
        _capability_of(members[0]).values(
            task_id=takers[1].task_id, classification_id=run_id
        )
    )
    await _marks_and_rebuilds(session, source, target)


async def test_a_label_write_that_changes_no_facet_marks_nothing(
    session: AsyncSession,
) -> None:
    """An UPDATE naming all three label columns that changes no label and keeps the task
    outside benchmark marks nothing."""
    dataset_id, members, _spare = await _built(session, "facet-still")
    members[0].visibility = TaskVisibility.PRIVATE
    await session.flush()
    await _marks_and_rebuilds(session, dataset_id)
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == members[0].task_id)
        .values(
            domain=Task.domain,
            category=Task.category,
            visibility=TaskVisibility.SHARED,
        )
    )
    assert await _marked(session) == set()


async def test_one_statement_adding_two_members_leaves_one_mark(
    session: AsyncSession,
) -> None:
    """One INSERT of two members hands the marker their publication twice, and it still
    stores one mark, as `test_repeated_writes_leave_one_mark_per_publication` holds."""
    dataset_id, _members, orphan = await _built(session, "facet-pair")
    second = await _orphan(session, "facet-pair-second")
    await _task_count(session, dataset_id, 4)
    await session.execute(
        sa.insert(CanonicalDatasetTask).values(
            [
                _membership(dataset_id, 2, orphan),
                _membership(dataset_id, 3, second),
            ]
        )
    )
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert list(await session.scalars(sa.select(Stale.dataset_id))) == [dataset_id]
