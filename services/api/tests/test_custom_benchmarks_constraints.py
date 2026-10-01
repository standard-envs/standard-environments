"""Custom benchmark tables refuse what the service must never write."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, RunGroup, Task

DIGEST = "sha256:" + "c" * 64


@asynccontextmanager
async def rejects(session, *, match: str):
    """Expect the database to refuse the write inside, with `match` in its error."""
    savepoint = await session.begin_nested()
    try:
        yield
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        assert match in str(exc).lower(), f"expected {match!r} in: {exc}"
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected the database to reject this write")


def _benchmark(owner: str, name: str = "mine", **overrides) -> CustomBenchmark:
    """An unsaved benchmark row for `owner`, valid unless overridden."""
    values = {
        "owner_id": owner,
        "name": name,
        "domain_keys": ["software_computing"],
        "capability_keys": ["coding_software_maintenance"],
        "taxonomy_version": "v1",
    }
    values.update(overrides)
    return CustomBenchmark(**values)


async def _task(session, owner: str) -> Task:
    """A saved task owned by `owner`, for a member row to point at."""
    task = Task(
        org=owner,
        name=f"fork-{uuid4().hex[:8]}",
        version=1,
        digest=DIGEST,
        contributor_id=owner,
        title="Fork",
    )
    session.add(task)
    await session.flush()
    return task


def _run_group(
    owner: str, *, dataset_id: UUID | None, custom_benchmark_id: UUID | None
) -> RunGroup:
    """An unsaved run group naming whichever sources are given."""
    return RunGroup(
        dataset_id=dataset_id,
        custom_benchmark_id=custom_benchmark_id,
        dataset_manifest_digest=DIGEST,
        submitted_by=owner,
        idempotency_key=f"key-{uuid4()}",
        request_digest=DIGEST,
        task_set_digest=DIGEST,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="docker",
    )


async def test_run_group_needs_exactly_one_task_source(session, users) -> None:
    """The database refuses a run group naming both or neither task source."""
    owner = users["contributor"]
    async with rejects(session, match="one_task_source"):
        session.add(_run_group(owner, dataset_id=None, custom_benchmark_id=None))
    async with rejects(session, match="one_task_source"):
        session.add(_run_group(owner, dataset_id=uuid4(), custom_benchmark_id=uuid4()))


async def test_member_is_pinned_to_the_task_digest(session, users) -> None:
    """A member row must name a task id and digest that match one task."""
    owner = users["contributor"]
    task = await _task(session, owner)
    benchmark = _benchmark(owner)
    session.add(benchmark)
    await session.flush()
    async with rejects(session, match="fk_custom_benchmark_task_exact"):
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest="sha256:" + "d" * 64,
            )
        )


async def test_live_names_are_unique_per_owner_but_archived_ones_are_not(
    session, users
) -> None:
    """The live-name index ignores archived benchmarks."""
    owner = users["contributor"]
    session.add(_benchmark(owner, archived_at=datetime.now(UTC)))
    session.add(_benchmark(owner))
    await session.flush()
    async with rejects(session, match="uq_custom_benchmarks_owner_name_live"):
        session.add(_benchmark(owner))
    session.add(_benchmark(users["reviewer"]))
    await session.flush()


async def test_visibility_is_closed(session, users) -> None:
    """Visibility outside the allowed values is refused by the database."""
    async with rejects(session, match="visibility_closed"):
        session.add(_benchmark(users["contributor"], visibility="shared"))


async def test_deleting_a_benchmark_takes_its_members(session, users) -> None:
    """Deleting a benchmark cascades to its member rows."""
    owner = users["contributor"]
    task = await _task(session, owner)
    benchmark = _benchmark(owner)
    session.add(benchmark)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    await session.execute(
        sa.delete(CustomBenchmark).where(
            CustomBenchmark.benchmark_id == benchmark.benchmark_id
        )
    )
    remaining = await session.scalar(
        sa.select(sa.func.count()).select_from(CustomBenchmarkTask)
    )
    assert remaining == 0
