"""Mounted heartbeats preserve deterministic exhaustion and retry transient failures."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL, _registered, _seed
from test_custom_benchmark_rounds_api import _benchmark
from test_sync_reads import sync_enabled  # noqa: F401 -- shared replica setup

from ge_api.db.tables import (
    ComparisonRead,
    ComparisonSourceVersion,
    SyncAuthorizationEpoch,
)
from ge_api.services import comparison_reads
from ge_api.services.comparison_reads import (
    ComparisonSelection,
    prepare_comparison_once,
    register_comparisons,
    renew_comparisons,
)
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import drain_score_queue

pytestmark = pytest.mark.usefixtures("sync_enabled")


@pytest.mark.parametrize("kind", ["oversized", "revision"])
@pytest.mark.parametrize("reopen", ["source", "epoch"])
async def test_unavailable_heartbeat_preserves_exhaustion_until_inputs_change(
    session, users, monkeypatch, kind, reopen
):
    """Keep deterministic work exhausted until source or authority changes."""
    benchmark, _tasks = await _benchmark(session, 1)
    if kind == "oversized":
        benchmark.description = "x" * (comparison_reads.MAX_DOCUMENT_BYTES + 1)
        await session.flush()
    await drain_score_queue(session)
    selection = ComparisonSelection(
        benchmark_id=benchmark.benchmark_id,
        revision="unknown-revision" if kind == "revision" else None,
    )
    await register_comparisons(
        session, PRINCIPAL, [selection], await authorization_epoch(session)
    )
    row = await session.scalar(sa.select(ComparisonRead))
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    build = AsyncMock(wraps=comparison_reads.comparison_document)
    monkeypatch.setattr(comparison_reads, "comparison_document", build)
    resolver = AsyncMock(return_value=PRINCIPAL)
    for _ in range(comparison_reads.MAX_ATTEMPTS):
        row.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        assert await prepare_comparison_once(factory, resolver)
        await session.refresh(row)
    assert row.state == "unavailable" and row.document is None
    assert row.attempts == comparison_reads.MAX_ATTEMPTS
    for _ in range(2):
        row.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await renew_comparisons(
            session,
            PRINCIPAL,
            [selection.request_key()],
            await authorization_epoch(session),
        )
        await session.refresh(row)
        assert row.attempts == comparison_reads.MAX_ATTEMPTS
        assert not await prepare_comparison_once(factory, resolver)
    assert build.await_count == comparison_reads.MAX_ATTEMPTS

    previous_source_version = row.source_version
    if reopen == "source":
        await session.execute(
            sa.update(ComparisonSourceVersion)
            .where(ComparisonSourceVersion.benchmark_id == benchmark.benchmark_id)
            .values(version=ComparisonSourceVersion.version + 1)
        )
        await session.refresh(row)
        assert row.attempts == comparison_reads.MAX_ATTEMPTS
    else:
        await session.execute(
            sa.update(SyncAuthorizationEpoch).values(
                version=SyncAuthorizationEpoch.version + 1
            )
        )
        await renew_comparisons(
            session,
            PRINCIPAL,
            [selection.request_key()],
            await authorization_epoch(session),
        )
        await session.refresh(row)
        assert row.attempts == 0
    assert await prepare_comparison_once(factory, resolver)
    await session.refresh(row)
    assert row.attempts == 1
    assert row.source_version == previous_source_version + (reopen == "source")
    assert build.await_count == comparison_reads.MAX_ATTEMPTS + 1
    assert row.state == "unavailable" and row.document is None


async def test_failed_heartbeat_reopens_exhausted_transient_work(
    session, users, monkeypatch
):
    """An active heartbeat still retries exhausted transient computation failures."""
    benchmark, *_rest = await _seed(session)
    selection, row = await _registered(session, benchmark)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    build = AsyncMock(side_effect=RuntimeError("temporary computation failure"))
    monkeypatch.setattr(comparison_reads, "comparison_document", build)
    resolver = AsyncMock(return_value=PRINCIPAL)
    for _ in range(comparison_reads.MAX_ATTEMPTS):
        row.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        assert await prepare_comparison_once(factory, resolver)
        await session.refresh(row)
    assert row.state == "failed" and row.document is None
    row.available_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.flush()
    await renew_comparisons(
        session,
        PRINCIPAL,
        [selection.request_key()],
        await authorization_epoch(session),
    )
    await session.refresh(row)
    assert row.attempts == 0 and row.state == "pending"
    build.side_effect = None
    build.return_value = {"version": 1}
    assert await prepare_comparison_once(factory, resolver)
    await session.refresh(row)
    assert row.state == "ready" and row.document == {"version": 1}
