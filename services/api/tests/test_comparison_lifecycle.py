"""Comparison lifecycle preserves transactional freshness and bounded work."""

import asyncio
import builtins
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL, _ready, _registered, _seed
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark
from test_sync_reads import sync_enabled  # noqa: F401 -- shared replica identity

from ge_api.db.tables import (
    ComparisonRead,
    ComparisonSourceVersion,
    CustomBenchmark,
    JobSubmission,
    SyncReadGrant,
    TrialReward,
    User,
)
from ge_api.services import comparison_reads
from ge_api.services.comparison_reads import (
    ComparisonSelection,
    comparison_document,
    prepare_comparison_once,
    register_comparisons,
)
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import as_user
from ge_core.ports.identity import Role


@pytest.mark.usefixtures("sync_enabled")
@pytest.mark.parametrize("denied", ["unknown", "lost_access"])
async def test_renewal_reports_missing_or_revoked_keys(client, session, users, denied):
    """A successful heartbeat never conceals a removed authorization or missing key."""
    benchmark, *_ = await _seed(session)
    selection, _row = await _ready(session, benchmark)
    key = selection.request_key()
    if denied == "unknown":
        key = ComparisonSelection(
            benchmark_id=benchmark.benchmark_id, offset=50
        ).request_key()
    else:
        benchmark.owner_id = STRANGER
        await session.flush()
    response = await client.post(
        "/sync/comparisons/renew", headers=as_user(OWNER), json={"requestKeys": [key]}
    )
    assert response.status_code == 404, response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.usefixtures("sync_enabled")
async def test_duplicate_renewal_keys_remain_successful(client, session, users):
    """Request deduplication does not turn an authorized heartbeat into a denial."""
    benchmark, *_ = await _seed(session)
    selection, _row = await _ready(session, benchmark)
    response = await client.post(
        "/sync/comparisons/renew",
        headers=as_user(OWNER),
        json={"requestKeys": [selection.request_key()] * 2},
    )
    assert response.status_code == 200, response.text
    assert response.json()["renewed"] == [selection.request_key()]


@pytest.mark.usefixtures("sync_enabled")
async def test_bulk_source_write_bumps_once_and_keeps_queue_position(session, users):
    """One bulk SQL write invalidates each benchmark once and retains its page."""
    benchmark, _task, _group, _job, trial = await _seed(session)
    await session.execute(
        sa.insert(TrialReward).values(
            [
                {"trial_id": trial.trial_id, "dimension": f"bulk-{index}", "value": 0.1}
                for index in range(200)
            ]
        )
    )
    _selection, row = await _ready(session, benchmark)
    version = await session.get(ComparisonSourceVersion, benchmark.benchmark_id)
    generation, source = row.generation, version.version
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.9)
    )
    await session.refresh(row)
    await session.refresh(version)
    assert row.generation == generation + 1
    assert version.version == source + 1
    assert row.document["marker"] == "published"
    pending_at = row.available_at
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.8)
    )
    await session.refresh(row)
    assert row.available_at == pending_at
    await session.refresh(version)
    unchanged = version.version
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.8)
    )
    await session.refresh(version)
    assert version.version == unchanged
    await session.execute(
        sa.delete(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    await session.refresh(row)
    await session.refresh(version)
    assert version.version == unchanged + 1
    assert row.document is None


@pytest.mark.usefixtures("sync_enabled")
async def test_cleanup_does_not_rewrite_already_cleared_rows(session, users):
    """Repeated scheduled cleanup leaves an already-cleared tuple untouched."""
    benchmark, *_ = await _seed(session)
    _selection, row = await _ready(session, benchmark)
    row.generation += 1
    row.dirty_since = datetime.now(UTC) - timedelta(minutes=11)
    await session.flush()
    await comparison_reads._clean_requests(session, datetime.now(UTC))
    ctid_query = sa.text(
        "SELECT ctid::text FROM comparison_reads WHERE snapshot_id=:id"
    )
    first = await session.scalar(ctid_query, {"id": row.snapshot_id})
    await comparison_reads._clean_requests(session, datetime.now(UTC))
    assert await session.scalar(ctid_query, {"id": row.snapshot_id}) == first
    await session.refresh(row)
    assert row.document is None


@pytest.mark.usefixtures("sync_enabled")
async def test_registration_and_poll_do_not_run_global_cleanup(
    session, users, monkeypatch
):
    """Admission and each work poll avoid cleanup scans and writes entirely."""
    benchmark, *_ = await _seed(session)
    clean = AsyncMock(side_effect=AssertionError("cleanup on hot path"))
    monkeypatch.setattr(comparison_reads, "_clean_requests", clean)
    await _registered(session, benchmark)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    clean.assert_not_called()


@pytest.mark.usefixtures("sync_enabled")
async def test_busy_preparation_runs_cleanup_only_once_per_interval(
    session, users, monkeypatch
):
    """Even an always-busy worker cleans once per minute rather than per leased row."""
    stop = asyncio.Event()
    clean = AsyncMock()
    calls = 0

    async def busy(*args):
        """Stop after three work polls without advancing the cleanup interval."""
        nonlocal calls
        calls += 1
        if calls == 3:
            stop.set()
        return True

    monkeypatch.setattr(comparison_reads, "_clean_requests", clean)
    monkeypatch.setattr(comparison_reads, "prepare_comparison_once", busy)
    factory = async_sessionmaker(
        bind=session.bind, join_transaction_mode="create_savepoint"
    )
    await comparison_reads.run_comparison_preparation(factory, AsyncMock(), stop)
    assert calls == 3
    clean.assert_awaited_once()


@pytest.mark.usefixtures("sync_enabled")
async def test_preparer_does_not_import_http_router(session, users, monkeypatch):
    """Background preparation never loads HTTP route wiring."""
    benchmark, *_ = await _seed(session)
    original = builtins.__import__

    def refuse_router(name, *args, **kwargs):
        """Reject the former router dependency without blocking other imports."""
        if name == "ge_api.routers.custom_benchmarks":
            raise AssertionError("background service imported HTTP router")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", refuse_router)
    document = await comparison_document(
        session, PRINCIPAL, ComparisonSelection(benchmark_id=benchmark.benchmark_id)
    )
    assert document["page"]["total"] == 1


async def _committed_seed(engine):
    """Seed a physical migrated database whose transactions can genuinely race."""
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    async with factory() as session, session.begin():
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await session.flush()
        benchmark, _task, _group, job, trial = await _seed(session)
        await session.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
        return factory, benchmark.benchmark_id, job.job_id, trial.trial_id


async def _admit(factory, benchmark_id):
    """Commit one initial subscription independently of a source transaction."""
    async with factory() as session, session.begin():
        allowed = await register_comparisons(
            session,
            PRINCIPAL,
            [ComparisonSelection(benchmark_id=benchmark_id)],
            await authorization_epoch(session),
        )
        assert len(allowed) == 1


@pytest.mark.parametrize("kind", ["grade", "purge", "trial_delete"])
async def test_source_before_initial_registration_cannot_publish_old_payload(
    isolated_engine, monkeypatch, kind
):
    """Publication waits for a source write and checks its committed version."""
    factory, benchmark_id, job_id, trial_id = await _committed_seed(isolated_engine)
    computed = asyncio.Event()
    original = comparison_reads.comparison_document

    async def observe(*args, **kwargs):
        """Signal after reading the old committed source, before publication begins."""
        result = await original(*args, **kwargs)
        computed.set()
        return result

    monkeypatch.setattr(comparison_reads, "comparison_document", observe)
    task = None
    async with factory() as writer:
        await writer.begin()
        if kind == "grade":
            await writer.execute(
                sa.update(TrialReward)
                .where(TrialReward.trial_id == trial_id)
                .values(value=0.75)
            )
        elif kind == "purge":
            await writer.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(purged_at=datetime.now(UTC))
            )
        else:
            from ge_api.db.tables import Trial

            await writer.execute(sa.delete(Trial).where(Trial.trial_id == trial_id))
        try:
            await _admit(factory, benchmark_id)
            task = asyncio.create_task(
                prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
            )
            await asyncio.wait_for(computed.wait(), timeout=10)
            await asyncio.sleep(0.05)
            assert not task.done(), "publication ignored an in-flight source version"
        finally:
            await writer.commit()
            if task is not None:
                assert await asyncio.wait_for(task, timeout=10)
    async with factory() as session, session.begin():
        row = await session.scalar(sa.select(ComparisonRead))
        assert row.document is None
        version = await session.get(ComparisonSourceVersion, benchmark_id)
        assert row.source_version < version.version
        row.available_at = datetime.now(UTC) - timedelta(seconds=1)
    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    async with factory() as session:
        row = await session.scalar(sa.select(ComparisonRead))
        version = await session.get(ComparisonSourceVersion, benchmark_id)
        assert row.source_version == version.version
        if kind == "grade":
            assert row.state == "ready"
            assert row.document["page"]["items"][0]["evidence"][0]["score"] == 0.75
        else:
            assert row.document is None or not row.document["page"]["items"]


async def test_source_commit_before_initial_registration_commit_is_detected(
    isolated_engine,
):
    """A source statement cannot lose invalidation behind an uncommitted new request."""
    factory, benchmark_id, _job_id, trial_id = await _committed_seed(isolated_engine)
    async with factory() as registration:
        await registration.begin()
        await register_comparisons(
            registration,
            PRINCIPAL,
            [ComparisonSelection(benchmark_id=benchmark_id)],
            await authorization_epoch(registration),
        )
        async with factory() as writer, writer.begin():
            await writer.execute(
                sa.update(TrialReward)
                .where(TrialReward.trial_id == trial_id)
                .values(value=0.75)
            )
        await registration.commit()
    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    async with factory() as session:
        row = await session.scalar(sa.select(ComparisonRead))
        assert row.document["page"]["items"][0]["evidence"][0]["score"] == 0.75
        assert not await prepare_comparison_once(
            factory, AsyncMock(return_value=PRINCIPAL)
        )


async def test_cleanup_cannot_see_uncommitted_registration_grant(isolated_engine):
    """MVCC prevents orphan cleanup from removing another transaction's new grant."""
    factory, benchmark_id, _job_id, _trial_id = await _committed_seed(isolated_engine)
    async with factory() as registration:
        await registration.begin()
        await register_comparisons(
            registration,
            PRINCIPAL,
            [ComparisonSelection(benchmark_id=benchmark_id)],
            await authorization_epoch(registration),
        )
        async with factory() as cleanup, cleanup.begin():
            await comparison_reads._clean_requests(cleanup, datetime.now(UTC))
        await registration.commit()
    async with factory() as session:
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(ComparisonRead))
            == 1
        )
        assert (
            await session.scalar(
                sa.select(sa.func.count())
                .select_from(SyncReadGrant)
                .where(SyncReadGrant.resource_kind == "comparison")
            )
            == 1
        )


@pytest.mark.usefixtures("sync_enabled")
async def test_hot_failed_request_does_not_starve_an_older_eligible_view(
    session, users, monkeypatch
):
    """Source updates preserve backoff, so another eligible page can publish."""
    hot, _task, _group, _job, trial = await _seed(session)
    other, *_ = await _seed(session)
    _selection, first = await _registered(session, hot)
    _selection, second = await _registered(session, other)
    first.available_at = datetime.now(UTC) - timedelta(seconds=2)
    second.available_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.flush()
    calls = []

    async def fail_hot(_session, _principal, selection, **_kwargs):
        """Keep the hot request failing while another viewer can publish normally."""
        calls.append(selection.benchmark_id)
        if selection.benchmark_id == hot.benchmark_id:
            raise ValueError("unavailable")
        return {"version": 1}

    monkeypatch.setattr(comparison_reads, "comparison_document", fail_hot)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    await session.refresh(first)
    backoff = first.available_at
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.75)
    )
    await session.refresh(first)
    assert first.available_at == backoff
    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    await session.refresh(second)
    assert calls == [hot.benchmark_id, other.benchmark_id]
    assert second.state == "ready"


async def test_parent_delete_and_publication_do_not_invert_locks(
    isolated_engine, monkeypatch
):
    """Publication waits before locking a counter held by a parent deletion cascade."""
    factory = async_sessionmaker(bind=isolated_engine, expire_on_commit=False)
    async with factory() as seed, seed.begin():
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        benchmark, _tasks = await _benchmark(seed, 0)
        benchmark_id = benchmark.benchmark_id
        await seed.execute(sa.text("SELECT set_sync_authorization_enabled(true)"))
    await _admit(factory, benchmark_id)
    computed = asyncio.Event()
    resume = asyncio.Event()
    original = comparison_reads.comparison_document

    async def pause(*args, **kwargs):
        """Pause after reading source data and before the publication transaction."""
        document = await original(*args, **kwargs)
        computed.set()
        await resume.wait()
        return document

    monkeypatch.setattr(comparison_reads, "comparison_document", pause)
    task = asyncio.create_task(
        prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    )
    try:
        await asyncio.wait_for(computed.wait(), timeout=10)
        async with factory() as deletion:
            await deletion.begin()
            await deletion.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            await deletion.execute(
                sa.delete(CustomBenchmark).where(
                    CustomBenchmark.benchmark_id == benchmark_id
                )
            )
            resume.set()
            await asyncio.sleep(0.05)
            assert not task.done()
            await deletion.commit()
        assert await asyncio.wait_for(task, timeout=5)
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async with factory() as session:
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(ComparisonRead))
            == 0
        )
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(ComparisonSourceVersion)
            )
            == 0
        )


async def test_private_counter_schema_round_trip_matches_orm(isolated_engine):
    """The private counter and captured revision survive a migration round trip."""
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from ge_api.db.base import Base

    path = (
        Path(__file__).parents[1] / "migrations/versions/20261019_comparison_reads.py"
    )
    spec = importlib.util.spec_from_file_location("comparison_revision", path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    stored_path = path.with_name("20261021_stored_leaderboard_reads.py")
    stored_spec = importlib.util.spec_from_file_location("stored_revision", stored_path)
    stored = importlib.util.module_from_spec(stored_spec)
    stored_spec.loader.exec_module(stored)
    queue_path = path.with_name("20261022_in_transaction_scores.py")
    queue_spec = importlib.util.spec_from_file_location("queue_revision", queue_path)
    queue = importlib.util.module_from_spec(queue_spec)
    queue_spec.loader.exec_module(queue)
    sort_path = path.with_name("20261025_leaderboard_sort.py")
    sort_spec = importlib.util.spec_from_file_location("sort_revision", sort_path)
    sort = importlib.util.module_from_spec(sort_spec)
    sort_spec.loader.exec_module(sort)
    page_path = path.with_name("20261027_stored_leaderboard_page.py")
    page_spec = importlib.util.spec_from_file_location("page_revision", page_path)
    page = importlib.util.module_from_spec(page_spec)
    page_spec.loader.exec_module(page)
    drop_path = path.with_name("20261023_drop_comparison_candidates.py")
    drop_spec = importlib.util.spec_from_file_location("drop_revision", drop_path)
    drop = importlib.util.module_from_spec(drop_spec)
    drop_spec.loader.exec_module(drop)

    def round_trip(connection):
        """Round-trip this revision inside the stored and queue ones, whose triggers
        use it, and the later sort column and drop of its selected-row column."""
        with Operations.context(MigrationContext.configure(connection)):
            page.downgrade()
            drop.downgrade()
            sort.downgrade()
            queue.downgrade()
            stored.downgrade()
            revision.downgrade()
            assert not sa.inspect(connection).has_table("comparison_source_versions")
            revision.upgrade()
            stored.upgrade()
            queue.upgrade()
            sort.upgrade()
            drop.upgrade()
            page.upgrade()
        inspector = sa.inspect(connection)
        for name, selected in revision.SOURCES.items():
            actual_names = {column["name"] for column in inspector.get_columns(name)}
            assert set(selected) <= actual_names, name
        for name in ("comparison_reads", "comparison_source_versions"):
            actual = {column["name"]: column for column in inspector.get_columns(name)}
            expected = Base.metadata.tables[name]
            assert set(actual) == set(expected.columns.keys())
            for column in expected.columns:
                assert actual[column.name]["nullable"] == column.nullable
                assert (
                    actual[column.name]["type"]._type_affinity
                    == column.type._type_affinity
                )
        assert not connection.scalar(
            sa.text(
                "SELECT count(*) FROM pg_publication_tables "
                "WHERE tablename = 'comparison_source_versions'"
            )
        )

    async with isolated_engine.begin() as connection:
        await connection.run_sync(round_trip)


@pytest.mark.usefixtures("sync_enabled")
async def test_policy_change_after_read_outside_admission_lock_is_rejected(
    client, session, users, monkeypatch
):
    """Shortening admission locking cannot authorize a policy read across revocation."""
    benchmark, *_ = await _seed(session)
    token = await client.post("/sync/token", headers=as_user(OWNER))
    original = comparison_reads.load_owned

    async def revoke_after_read(*args, **kwargs):
        """Revoke ownership immediately after the policy approved this viewer."""
        result = await original(*args, **kwargs)
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark.benchmark_id)
            .values(owner_id=STRANGER)
        )
        return result

    monkeypatch.setattr(comparison_reads, "load_owned", revoke_after_read)
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token.json()['token']}"},
        json={
            "resources": [],
            "comparisons": [{"benchmarkId": str(benchmark.benchmark_id)}],
        },
    )
    assert response.status_code == 503, response.text
