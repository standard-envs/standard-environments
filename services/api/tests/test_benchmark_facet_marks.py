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
    _marks_and_rebuilds,
)

import ge_api.services.site_counts as site_counts_service
from ge_api.db.tables import Task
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
