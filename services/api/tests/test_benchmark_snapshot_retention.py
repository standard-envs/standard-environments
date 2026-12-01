"""Snapshot retention is bounded across an owner's benchmark revisions."""

import pytest
from custom_benchmark_rounds_api_support import _benchmark, _digest

from ge_api import custom_benchmark_limits
from ge_api.db.tables import BenchmarkMembershipSnapshot
from ge_api.services.run_groups import RunGroupRefused, retain_benchmark_snapshot


@pytest.mark.parametrize(
    "limit", ["BENCHMARK_SNAPSHOT_BYTE_LIMIT", "BENCHMARK_SNAPSHOT_COUNT_LIMIT"]
)
async def test_owner_quota_spans_benchmarks_and_allows_reuse(
    session, users, monkeypatch, limit
):
    """A full owner budget permits existing snapshots but refuses another revision."""
    first, tasks = await _benchmark(session, 1)
    second, _ = await _benchmark(session, 1)
    members = {str(tasks[0].task_id): tasks[0].digest}
    digest = await retain_benchmark_snapshot(session, first.benchmark_id, members)
    stored = await session.get(
        BenchmarkMembershipSnapshot, (first.benchmark_id, digest)
    )
    cap = stored.size_bytes if limit == "BENCHMARK_SNAPSHOT_BYTE_LIMIT" else 1
    monkeypatch.setattr(custom_benchmark_limits, limit, cap)
    assert (
        await retain_benchmark_snapshot(session, first.benchmark_id, members) == digest
    )
    with pytest.raises(RunGroupRefused, match="snapshot retention limit"):
        await retain_benchmark_snapshot(session, second.benchmark_id, members)
    with pytest.raises(RunGroupRefused, match="snapshot retention limit"):
        await retain_benchmark_snapshot(
            session, first.benchmark_id, {str(tasks[0].task_id): _digest("new")}
        )


async def test_concurrent_revisions_share_atomic_owner_quota(
    isolated_engine, monkeypatch
):
    """Two concurrent revisions cannot both consume the owner's final slot."""
    import asyncio

    from custom_benchmark_rounds_api_support import OWNER
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        first, tasks = await _benchmark(seed, 1)
        second, _ = await _benchmark(seed, 1)
        await seed.commit()
    monkeypatch.setattr(custom_benchmark_limits, "BENCHMARK_SNAPSHOT_COUNT_LIMIT", 1)

    async def retain(benchmark, index):
        """Commit one revision using an independent connection."""
        async with factory() as db:
            try:
                await retain_benchmark_snapshot(
                    db,
                    benchmark.benchmark_id,
                    {str(tasks[0].task_id): _digest(str(index))},
                )
                await db.commit()
                return True
            except RunGroupRefused:
                await db.rollback()
                return False

    assert sorted(await asyncio.gather(retain(first, 1), retain(second, 2))) == [
        False,
        True,
    ]


async def test_uncompressed_bytes_accumulate_per_owner(session, users, monkeypatch):
    """Two individually affordable revisions exceed one owner's combined byte cap."""
    from custom_benchmark_rounds_api_support import STRANGER

    benchmark, tasks = await _benchmark(session, 1)
    members = {str(tasks[0].task_id): tasks[0].digest}
    digest = await retain_benchmark_snapshot(session, benchmark.benchmark_id, members)
    stored = await session.get(
        BenchmarkMembershipSnapshot, (benchmark.benchmark_id, digest)
    )
    monkeypatch.setattr(
        custom_benchmark_limits, "BENCHMARK_SNAPSHOT_BYTE_LIMIT", stored.size_bytes + 1
    )
    with pytest.raises(RunGroupRefused, match="snapshot retention limit"):
        await retain_benchmark_snapshot(
            session, benchmark.benchmark_id, {str(tasks[0].task_id): _digest("new")}
        )
    other, _ = await _benchmark(session, 1)
    other.owner_id = STRANGER
    await session.flush()
    assert (
        await retain_benchmark_snapshot(session, other.benchmark_id, members) == digest
    )
