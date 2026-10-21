"""A launched run invalidates an already-published comparison at its first insert."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_comparison_reads import PRINCIPAL, _registered, _seed
from test_custom_benchmark_rounds_api import _trial
from test_sync_reads import sync_enabled  # noqa: F401 -- live replica identity

from ge_api.db.tables import (
    ComparisonSourceVersion,
    RunGroup,
    RunGroupTask,
)
from ge_api.services.comparison_reads import (
    prepare_comparison_once,
    renew_comparisons,
)
from ge_api.services.leaderboard_groups import read_groups
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import drain_score_queue

pytestmark = pytest.mark.usefixtures("sync_enabled")


async def test_new_run_insert_invalidates_and_rebuilds_published_comparison(
    session, users
):
    """Detect the run insert before subsequent launch writes can mask it."""
    benchmark, task, previous_group, _job, _trial_row = await _seed(session)
    selection, row = await _registered(session, benchmark)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    resolve = AsyncMock(return_value=PRINCIPAL)
    assert await prepare_comparison_once(factory, resolve)
    await session.refresh(row)
    assert row.state == "ready"
    assert row.generation == row.published_generation
    assert len(row.document["page"]["items"][0]["evidence"]) == 1
    generation = row.generation
    before = await session.scalar(
        sa.select(ComparisonSourceVersion.version).where(
            ComparisonSourceVersion.benchmark_id == benchmark.benchmark_id
        )
    )
    retained_fields = (
        "custom_benchmark_id",
        "benchmark_snapshot_digest",
        "dataset_manifest_digest",
        "submitted_by",
        "request_digest",
        "task_set_digest",
        "n_attempts",
        "selected_task_count",
        "total_task_count",
        "target_count",
        "retry_max_retries",
        "retry_spend_ceiling_usd",
        "planned_trial_count",
        "environment",
    )
    new_run = RunGroup(
        **{name: getattr(previous_group, name) for name in retained_fields},
        idempotency_key=uuid4().hex,
    )
    session.add(new_run)
    await session.flush()
    await session.refresh(row)
    assert row.generation == generation + 1
    assert (
        await session.scalar(
            sa.select(ComparisonSourceVersion.version).where(
                ComparisonSourceVersion.benchmark_id == benchmark.benchmark_id
            )
        )
        == before + 1
    )

    session.add(
        RunGroupTask(
            group_id=new_run.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    await session.flush()
    await _trial(session, new_run, task, reward=0.75)
    await drain_score_queue(session)
    # Run topology changes the conservative global epoch; reauthorize before publish.
    await renew_comparisons(
        session,
        PRINCIPAL,
        [selection.request_key()],
        await authorization_epoch(session),
    )
    assert await prepare_comparison_once(factory, resolve)
    await session.refresh(row)
    assert row.state == "ready" and row.published_generation == row.generation
    evidence = row.document["page"]["items"][0]["evidence"]
    assert {item["group_id"] for item in evidence} == {
        str(previous_group.group_id),
        str(new_run.group_id),
    }
    assert row.document["page"]["items"][0]["mean_score"] == pytest.approx(0.5)
    summary = await read_groups(session, benchmark, PRINCIPAL, summary_only=True)
    assert row.document["groups"] == summary.model_dump(mode="json")
