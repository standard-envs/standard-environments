"""Comparison admission and publication limits keep oversized work on REST."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL, _registered, _seed
from test_sync_reads import sync_enabled  # noqa: F401 -- shared replica setup

from ge_api.db.tables import ComparisonRead, CustomBenchmark, User
from ge_api.services import comparison_reads
from ge_api.services.comparison_reads import (
    ComparisonSelection,
    prepare_comparison_once,
    register_comparisons,
)
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role

pytestmark = pytest.mark.usefixtures("sync_enabled")


async def test_global_admission_cap_spans_viewers(session, users):
    """Many viewers can fill, but cannot exceed, the shared admission limit."""
    benchmark, *_rest = await _seed(session)
    per_viewer = comparison_reads.MAX_REQUESTS_PER_USER
    global_limit = comparison_reads.MAX_ACTIVE_REQUESTS
    viewer_count = (global_limit + per_viewer - 1) // per_viewer + 1
    synthetic_ids = [
        f"comparison-cap-viewer-{index}" for index in range(viewer_count - 1)
    ]
    session.add_all(
        User(user_id=user_id, role=Role.CONTRIBUTOR) for user_id in synthetic_ids
    )
    await session.flush()
    session.add_all(
        CustomBenchmark(
            owner_id=user_id,
            name=f"comparison-cap-{index}-{uuid4().hex[:6]}",
            domain_keys=benchmark.domain_keys,
            capability_keys=benchmark.capability_keys,
            taxonomy_version=benchmark.taxonomy_version,
        )
        for index, user_id in enumerate(synthetic_ids)
    )
    await session.flush()
    benchmarks = {
        row.owner_id: row
        for row in await session.scalars(
            sa.select(CustomBenchmark).where(
                CustomBenchmark.owner_id.in_(synthetic_ids)
            )
        )
    }
    viewers = [PRINCIPAL]
    viewers.extend(
        Principal(user_id=user_id, role=Role.CONTRIBUTOR) for user_id in synthetic_ids
    )

    total_admitted = 0
    refused = 0
    for principal in viewers:
        owned_benchmark = (
            benchmark
            if principal.user_id == PRINCIPAL.user_id
            else benchmarks[principal.user_id]
        )
        remaining = global_limit - total_admitted
        request_count = min(per_viewer, remaining + 1)
        admitted = await register_comparisons(
            session,
            principal,
            [
                ComparisonSelection(
                    benchmark_id=owned_benchmark.benchmark_id,
                    offset=index * 50,
                )
                for index in range(request_count)
            ],
            await authorization_epoch(session),
        )
        assert len(admitted) == min(request_count, remaining)
        total_admitted += len(admitted)
        refused += request_count - len(admitted)

    assert total_admitted == global_limit
    assert refused == 1
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ComparisonRead))
        == global_limit
    )


async def test_oversized_document_is_not_published_and_rest_stays_available(
    client, session, users
):
    """An actual over-limit payload stays unavailable to Zero and readable by REST."""
    benchmark, *_rest = await _seed(session)
    benchmark.description = "x" * (comparison_reads.MAX_DOCUMENT_BYTES + 1)
    await session.flush()
    _selection, row = await _registered(session, benchmark)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )

    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    await session.refresh(row)
    assert row.document is None
    assert row.state == "unavailable"
    assert row.published_generation == 0

    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        headers=as_user(PRINCIPAL.user_id),
    )
    assert response.status_code == 200, response.text
