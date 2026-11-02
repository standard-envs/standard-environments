"""The landing's catalog counts, recounted when the catalog changes. The session never
commits, so each test fires the deferred recount per statement."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_dataset_reads_api import _digest, _member, _publication

import ge_api.services.site_counts as site_counts_service
from ge_api.db.tables import CanonicalDatasetTask, SiteCounts, Task
from ge_api.services.dataset_filters import (
    PublicationFilters,
    current_publication_ids,
    matching_members,
)
from ge_api.services.dataset_reads import list_publications
from ge_core.models.task import TaskVisibility

pytestmark = pytest.mark.usefixtures("users")


async def _immediate(session: AsyncSession) -> None:
    """Recount at the end of each statement instead of at commit."""
    await session.execute(sa.text("SET CONSTRAINTS site_counts_recount IMMEDIATE"))


async def _stored(session: AsyncSession) -> tuple[int, int]:
    """The ledger's (benchmarks, tasks)."""
    row = (
        await session.execute(sa.select(SiteCounts.benchmarks, SiteCounts.tasks))
    ).one()
    return row.benchmarks, row.tasks


async def _visitor_view(session: AsyncSession) -> tuple[int, int]:
    """(benchmarks, tasks) from the library's own visitor predicates, in Python."""
    listing = await list_publications(session, None, limit=1, offset=0)
    members = (
        matching_members(None, PublicationFilters())
        .where(CanonicalDatasetTask.dataset_id.in_(current_publication_ids()))
        .subquery()
    )
    tasks = await session.scalar(
        sa.select(sa.func.count(sa.distinct(members.c.task_id)))
    )
    return listing.total, tasks or 0


async def _assert_parity(session: AsyncSession) -> tuple[int, int]:
    """The stored row equals the library's count for a signed-out visitor."""
    stored = await _stored(session)
    assert stored == await _visitor_view(session)
    return stored


async def _add_member(
    session: AsyncSession, dataset_id: UUID, task: Task, ordinal: int
) -> None:
    """Pin an existing task into another publication, as the publisher does."""
    seed = f"{dataset_id}-{ordinal}"
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset_id,
            ordinal=ordinal,
            source_task_id=f"upstream-{seed}",
            harbor_name=f"harbor/shared-{seed}",
            bundle_path=f"tasks/shared/{seed}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(seed + "b"),
            step_count=3,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=2,
            dimensions=["correctness"],
            app_identities=["app-shared"],
        )
    )
    await session.flush()


async def test_a_new_publication_adds_its_visible_tasks(session: AsyncSession) -> None:
    """A new publication adds one benchmark and its visible tasks."""
    await _immediate(session)
    benchmarks, tasks = await _assert_parity(session)
    alpha = await _publication(session, name="sc-alpha", seed="sca", task_count=3)
    for ordinal in range(3):
        await _member(session, alpha, ordinal=ordinal, seed="sca")
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 3)


async def test_a_task_leaving_benchmark_visibility_leaves_the_count(
    session: AsyncSession,
) -> None:
    """A member task leaving `benchmark` drops out of the count, and returns with it."""
    await _immediate(session)
    benchmarks, tasks = await _assert_parity(session)
    beta = await _publication(session, name="sc-beta", seed="scb", task_count=2)
    await _member(session, beta, ordinal=0, seed="scb")
    moved = await _member(session, beta, ordinal=1, seed="scb")
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 2)

    moved.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 1)

    moved.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 2)


async def test_a_task_in_two_benchmarks_counts_once(session: AsyncSession) -> None:
    """A task in two current publications is one task."""
    await _immediate(session)
    benchmarks, tasks = await _assert_parity(session)
    first = await _publication(session, name="sc-first", seed="scf", task_count=1)
    shared = await _member(session, first, ordinal=0, seed="scf")
    second = await _publication(session, name="sc-second", seed="scs", task_count=1)
    await _add_member(session, second, shared, 0)
    assert await _assert_parity(session) == (benchmarks + 2, tasks + 1)


async def test_a_newer_version_replaces_the_older_one(session: AsyncSession) -> None:
    """Only the newest publication per name counts, with its own members."""
    await _immediate(session)
    benchmarks, tasks = await _assert_parity(session)
    old = await _publication(session, name="sc-gamma", seed="scg1", task_count=3)
    for ordinal in range(3):
        await _member(session, old, ordinal=ordinal, seed="scg1")
    new = await _publication(
        session, name="sc-gamma", version="2.0.0", seed="scg2", task_count=1
    )
    await _member(session, new, ordinal=0, seed="scg2")
    # Both rows share now() in one transaction; move the old one back so v2 is current.
    await session.execute(
        sa.text(
            "UPDATE canonical_dataset_publications "
            "SET created_at = created_at - interval '1 day' WHERE dataset_id = :id"
        ),
        {"id": old},
    )
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 1)


async def test_the_recount_waits_for_commit(session: AsyncSession) -> None:
    """Catalog writes leave the row alone until the transaction commits."""
    before = await _stored(session)
    delta = await _publication(session, name="sc-delta", seed="scd", task_count=1)
    await _member(session, delta, ordinal=0, seed="scd")
    assert await _stored(session) == before

    await _immediate(session)
    assert await _assert_parity(session) == (before[0] + 1, before[1] + 1)


async def test_the_counts_route_is_public(client, session: AsyncSession) -> None:
    """Anyone reads the stored counts with no credential, and nothing caches them."""
    await _immediate(session)
    alpha = await _publication(session, name="sc-route", seed="scr", task_count=1)
    await _member(session, alpha, ordinal=0, seed="scr")
    benchmarks, tasks = await _assert_parity(session)

    response = await client.get("/blog/site-counts")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert (body["benchmarks"], body["tasks"]) == (benchmarks, tasks)
    assert "harnesses" in body and "updated_at" in body


def _lending(session: AsyncSession):
    """A sessionmaker stand-in that hands out the test's own rolled-back session."""

    @asynccontextmanager
    async def lend() -> AsyncIterator[AsyncSession]:
        """Yield the fixture session without closing it."""
        yield session

    return lend


async def test_api_start_records_the_roster_size(
    session: AsyncSession, monkeypatch
) -> None:
    """An API start stores the installed roster's size."""
    monkeypatch.setattr(
        site_counts_service, "native_agent_definitions", lambda: ("a", "b", "c")
    )
    await site_counts_service.record_harness_count(_lending(session))
    assert await session.scalar(sa.select(SiteCounts.harnesses)) == 3


async def test_a_roster_failure_keeps_the_last_count(
    session: AsyncSession, monkeypatch
) -> None:
    """A roster that fails to load leaves the last stored count."""
    monkeypatch.setattr(
        site_counts_service, "native_agent_definitions", lambda: ("a", "b")
    )
    await site_counts_service.record_harness_count(_lending(session))

    def broken() -> tuple[str, ...]:
        """Discovery failing at start."""
        raise RuntimeError("harbor import failed")

    monkeypatch.setattr(site_counts_service, "native_agent_definitions", broken)
    await site_counts_service.record_harness_count(_lending(session))
    assert await session.scalar(sa.select(SiteCounts.harnesses)) == 2


async def test_shutdown_waits_for_the_cancelled_roster_count() -> None:
    """Shutdown waits for the cancelled count, so its session closes first."""
    started = asyncio.Event()
    closed: list[bool] = []

    async def holding_a_session() -> None:
        """Stands in for a count still holding its session at shutdown."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    task = asyncio.create_task(holding_a_session())
    await started.wait()
    await site_counts_service.cancel_harness_count(task)
    assert task.done() and closed == [True]
